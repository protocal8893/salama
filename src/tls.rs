//! TLS for `veloapi.Postgres` (rustls with ring): libpq's `sslmode` and `sslrootcert`, taken from
//! the DSN, as a connector for tokio-postgres.
//!
//! tokio-postgres itself knows only disable/prefer/require and nothing about certificates, so both
//! options are taken out of the DSN here before it parses the rest.

use std::future::Future;
use std::io;
use std::pin::Pin;
use std::sync::Arc;
use std::task::{Context, Poll};

use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
use rustls::client::{verify_server_cert_signed_by_trust_anchor, verify_server_name};
use rustls::crypto::{verify_tls12_signature, verify_tls13_signature, WebPkiSupportedAlgorithms};
use rustls::pki_types::pem::PemObject;
use rustls::pki_types::{CertificateDer, ServerName, UnixTime};
use rustls::server::ParsedCertificate;
use rustls::{CertificateError, ClientConfig, DigitallySignedStruct, RootCertStore, SignatureScheme};
use sha2::{Digest, Sha256, Sha384, Sha512};
use tokio::io::{AsyncRead, AsyncWrite, ReadBuf};
use tokio_postgres::config::SslMode;
use tokio_postgres::tls::{ChannelBinding, MakeTlsConnect, TlsConnect, TlsStream};

type BoxError = Box<dyn std::error::Error + Send + Sync>;

// ------------------------------------------------------------------ DSN

/// The TLS part of a DSN: `sslmode` and `sslrootcert`.
#[derive(Debug, Default, PartialEq)]
struct Options {
    mode: Option<String>,
    root: Option<String>,
}

impl Options {
    /// Keeps the value when `key` is one of ours.
    fn take(&mut self, key: &str, value: &str) -> bool {
        match key {
            "sslmode" => self.mode = Some(value.to_owned()),
            "sslrootcert" => self.root = Some(value.to_owned()),
            _ => return false,
        }
        true
    }
}

/// Splits a DSN (URL or `key=value` form) into what tokio-postgres parses and the TLS options.
fn split_dsn(dsn: &str) -> Result<(String, Options), String> {
    let mut opts = Options::default();
    if dsn.starts_with("postgres://") || dsn.starts_with("postgresql://") {
        // a '?' in the password is not the start of the parameters
        let after_user = dsn.find('@').unwrap_or(0);
        let Some(q) = dsn[after_user..].find('?').map(|i| i + after_user) else {
            return Ok((dsn.to_owned(), opts));
        };
        let mut rest = Vec::new();
        for pair in dsn[q + 1..].split('&').filter(|p| !p.is_empty()) {
            let (k, v) = pair.split_once('=').unwrap_or((pair, ""));
            let v = percent_encoding::percent_decode_str(v).decode_utf8().map_err(|e| format!("{k}: {e}"))?;
            if !opts.take(k, &v) {
                rest.push(pair);
            }
        }
        let base = &dsn[..q];
        let out = if rest.is_empty() { base.to_owned() } else { format!("{base}?{}", rest.join("&")) };
        return Ok((out, opts));
    }
    // key = value, 'quoted value', \' and \\ escapes, spaces allowed around '='
    let mut out = String::with_capacity(dsn.len());
    let mut it = dsn.char_indices().peekable();
    loop {
        while it.next_if(|(_, c)| c.is_whitespace()).is_some() {}
        let Some(&(start, _)) = it.peek() else { break };
        let mut key = String::new();
        while let Some((_, c)) = it.next_if(|(_, c)| *c != '=' && !c.is_whitespace()) {
            key.push(c);
        }
        while it.next_if(|(_, c)| c.is_whitespace()).is_some() {}
        if it.next_if(|(_, c)| *c == '=').is_none() {
            return Ok((dsn.to_owned(), Options::default())); // malformed: tokio-postgres says how
        }
        while it.next_if(|(_, c)| c.is_whitespace()).is_some() {}
        let quoted = it.next_if(|(_, c)| *c == '\'').is_some();
        let mut value = String::new();
        while let Some((_, c)) = it.next_if(|(_, c)| if quoted { *c != '\'' } else { !c.is_whitespace() }) {
            match c {
                '\\' => value.extend(it.next().map(|(_, c)| c)),
                c => value.push(c),
            }
        }
        if quoted && it.next().is_none() {
            return Ok((dsn.to_owned(), Options::default())); // unterminated quote
        }
        let end = it.peek().map_or(dsn.len(), |(i, _)| *i);
        if !opts.take(&key, &value) {
            out.push_str(dsn[start..end].trim_end());
            out.push(' ');
        }
    }
    out.truncate(out.trim_end().len());
    Ok((out, opts))
}

/// Parses a DSN: the tokio-postgres configuration and the TLS connector its `sslmode` asks for.
pub fn parse_dsn(dsn: &str) -> Result<(tokio_postgres::Config, Connector), String> {
    let (rest, opts) = split_dsn(dsn)?;
    let mut cfg: tokio_postgres::Config = rest.parse().map_err(|e: tokio_postgres::Error| e.to_string())?;
    let root = opts.root.as_deref().filter(|r| !r.is_empty());
    let (mode, verify) = match opts.mode.as_deref().unwrap_or("prefer") {
        "disable" => (SslMode::Disable, Verify::None),
        "prefer" => (SslMode::Prefer, Verify::None),
        // as libpq: with a CA file, "require" checks the certificate like "verify-ca"
        "require" if root.is_some() => (SslMode::Require, Verify::Ca),
        "require" => (SslMode::Require, Verify::None),
        "verify-ca" => (SslMode::Require, Verify::Ca),
        "verify-full" => (SslMode::Require, Verify::Full),
        other => return Err(format!("sslmode {other:?}: use disable, prefer, require, verify-ca or verify-full")),
    };
    cfg.ssl_mode(mode);
    if cfg.get_hosts().is_empty() {
        // only hostaddr given: TLS needs a name to check, which is then the address itself
        for addr in cfg.get_hostaddrs().to_vec() {
            cfg.host(addr.to_string());
        }
    }
    Ok((cfg, Connector::new(verify, root)?))
}

// ------------------------------------------------------------------ certificates

#[derive(Debug, Clone, Copy, PartialEq)]
enum Verify {
    /// encrypted, but whoever answers is accepted
    None,
    /// the certificate must come from a trusted CA
    Ca,
    /// ... and be for the host we connect to
    Full,
}

#[derive(Debug)]
struct Verifier {
    verify: Verify,
    roots: RootCertStore,
    /// the certificates of `sslrootcert` as they are (see `verify_server_cert`)
    pinned: Vec<CertificateDer<'static>>,
    algs: WebPkiSupportedAlgorithms,
}

impl ServerCertVerifier for Verifier {
    fn verify_server_cert(
        &self,
        end_entity: &CertificateDer<'_>,
        intermediates: &[CertificateDer<'_>],
        server_name: &ServerName<'_>,
        _ocsp: &[u8],
        now: UnixTime,
    ) -> Result<ServerCertVerified, rustls::Error> {
        if self.verify == Verify::None {
            return Ok(ServerCertVerified::assertion());
        }
        let cert = ParsedCertificate::try_from(end_entity)?;
        match verify_server_cert_signed_by_trust_anchor(&cert, &self.roots, intermediates, now, self.algs.all) {
            Ok(()) => {}
            // `openssl req -x509` marks its certificate as a CA, which webpki refuses for a server.
            // It is fine when sslrootcert holds that very certificate (its dates were checked first).
            Err(e) if is_ca_as_server(&e) && self.pinned.iter().any(|c| c == end_entity) => {}
            Err(e) => return Err(e),
        }
        if self.verify == Verify::Full {
            verify_server_name(&cert, server_name)?;
        }
        Ok(ServerCertVerified::assertion())
    }

    // the server must always prove that it holds the key of the certificate it sent
    fn verify_tls12_signature(&self, msg: &[u8], cert: &CertificateDer<'_>, dss: &DigitallySignedStruct) -> Result<HandshakeSignatureValid, rustls::Error> {
        verify_tls12_signature(msg, cert, dss, &self.algs)
    }

    fn verify_tls13_signature(&self, msg: &[u8], cert: &CertificateDer<'_>, dss: &DigitallySignedStruct) -> Result<HandshakeSignatureValid, rustls::Error> {
        verify_tls13_signature(msg, cert, dss, &self.algs)
    }

    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        self.algs.supported_schemes()
    }
}

fn is_ca_as_server(e: &rustls::Error) -> bool {
    match e {
        rustls::Error::InvalidCertificate(CertificateError::Other(o)) => {
            matches!(o.0.downcast_ref::<webpki::Error>(), Some(webpki::Error::CaUsedAsEndEntity))
        }
        _ => false,
    }
}

/// The trusted CAs: the PEM file, or the operating system's when there is none (or "system").
fn load_roots(file: Option<&str>) -> Result<(RootCertStore, Vec<CertificateDer<'static>>), String> {
    let mut roots = RootCertStore::empty();
    let Some(path) = file.filter(|f| *f != "system") else {
        let found = rustls_native_certs::load_native_certs();
        roots.add_parsable_certificates(found.certs);
        if roots.is_empty() {
            return Err("no CA certificates found on this system: give a CA file with sslrootcert=PATH".into());
        }
        return Ok((roots, Vec::new()));
    };
    let bad = |e: &dyn std::fmt::Display| format!("sslrootcert {path:?}: {e}");
    let certs: Vec<CertificateDer<'static>> =
        CertificateDer::pem_file_iter(path).and_then(|it| it.collect()).map_err(|e| bad(&e))?;
    if certs.is_empty() {
        return Err(bad(&"no PEM certificates in this file"));
    }
    for c in &certs {
        roots.add(c.clone()).map_err(|e| bad(&e))?;
    }
    Ok((roots, certs))
}

// ------------------------------------------------------------------ connector

#[derive(Clone)]
pub struct Connector {
    config: Arc<ClientConfig>,
    verify: Verify,
}

impl Connector {
    fn new(verify: Verify, root: Option<&str>) -> Result<Connector, String> {
        let provider = Arc::new(rustls::crypto::ring::default_provider());
        let (roots, pinned) = if verify == Verify::None { (RootCertStore::empty(), Vec::new()) } else { load_roots(root)? };
        let verifier = Verifier { verify, roots, pinned, algs: provider.signature_verification_algorithms };
        let mut config = ClientConfig::builder_with_provider(provider)
            .with_safe_default_protocol_versions()
            .map_err(|e| e.to_string())?
            .dangerous()
            .with_custom_certificate_verifier(Arc::new(verifier))
            .with_no_client_auth();
        config.alpn_protocols = vec![b"postgresql".to_vec()]; // needed by sslnegotiation=direct
        Ok(Connector { config: Arc::new(config), verify })
    }
}

impl<S: AsyncRead + AsyncWrite + Unpin + Send + 'static> MakeTlsConnect<S> for Connector {
    type Stream = Stream<S>;
    type TlsConnect = Handshake;
    type Error = BoxError;

    fn make_tls_connect(&mut self, host: &str) -> Result<Handshake, BoxError> {
        let name = match ServerName::try_from(host.to_owned()) {
            Ok(n) => Some(n),
            // Not a name a certificate can have. Nothing to compare it with unless verify-full; an
            // address as the name means no SNI is sent. (Empty for a Unix socket: TLS is not used.)
            Err(_) if self.verify != Verify::Full => Some(ServerName::IpAddress(std::net::Ipv4Addr::UNSPECIFIED.into())),
            Err(_) => None,
        };
        Ok(Handshake { config: self.config.clone(), name, host: host.to_owned() })
    }
}

pub struct Handshake {
    config: Arc<ClientConfig>,
    name: Option<ServerName<'static>>,
    host: String,
}

impl<S: AsyncRead + AsyncWrite + Unpin + Send + 'static> TlsConnect<S> for Handshake {
    type Stream = Stream<S>;
    type Error = BoxError;
    type Future = Pin<Box<dyn Future<Output = Result<Stream<S>, BoxError>> + Send>>;

    fn connect(self, stream: S) -> Self::Future {
        Box::pin(async move {
            let name = self.name.ok_or_else(|| format!("sslmode=verify-full: {:?} is not a valid host name", self.host))?;
            Ok(Stream(tokio_rustls::TlsConnector::from(self.config).connect(name, stream).await?))
        })
    }
}

pub struct Stream<S>(tokio_rustls::client::TlsStream<S>);

impl<S: AsyncRead + AsyncWrite + Unpin> TlsStream for Stream<S> {
    /// Ties the password exchange (SCRAM-SHA-256-PLUS) to this TLS session: somebody in the middle
    /// with a certificate of their own cannot pass it on, even with sslmode=require.
    fn channel_binding(&self) -> ChannelBinding {
        let certs = self.0.get_ref().1.peer_certificates();
        match certs.and_then(|c| c.first()).and_then(|c| end_point_hash(c)) {
            Some(h) => ChannelBinding::tls_server_end_point(h),
            None => ChannelBinding::none(),
        }
    }
}

impl<S: AsyncRead + AsyncWrite + Unpin> AsyncRead for Stream<S> {
    fn poll_read(mut self: Pin<&mut Self>, cx: &mut Context<'_>, buf: &mut ReadBuf<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.0).poll_read(cx, buf)
    }
}

impl<S: AsyncRead + AsyncWrite + Unpin> AsyncWrite for Stream<S> {
    fn poll_write(mut self: Pin<&mut Self>, cx: &mut Context<'_>, buf: &[u8]) -> Poll<io::Result<usize>> {
        Pin::new(&mut self.0).poll_write(cx, buf)
    }
    fn poll_write_vectored(mut self: Pin<&mut Self>, cx: &mut Context<'_>, bufs: &[io::IoSlice<'_>]) -> Poll<io::Result<usize>> {
        Pin::new(&mut self.0).poll_write_vectored(cx, bufs)
    }
    fn is_write_vectored(&self) -> bool {
        self.0.is_write_vectored()
    }
    fn poll_flush(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.0).poll_flush(cx)
    }
    fn poll_shutdown(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.0).poll_shutdown(cx)
    }
}

/// One DER element: (tag, content, what follows it).
fn der(b: &[u8]) -> Option<(u8, &[u8], &[u8])> {
    let (&tag, b) = b.split_first()?;
    let (&first, b) = b.split_first()?;
    let (len, b) = if first < 0x80 {
        (first as usize, b)
    } else {
        let n = (first & 0x7f) as usize;
        if n == 0 || n > 4 {
            return None;
        }
        (b.get(..n)?.iter().fold(0usize, |l, x| l << 8 | *x as usize), &b[n..])
    };
    Some((tag, b.get(..len)?, &b[len..]))
}

/// RFC 5929 tls-server-end-point: the certificate hashed with the hash of its own signature
/// (SHA-256 in place of MD5 and SHA-1). None when that signature has no such hash (Ed25519, PSS).
fn end_point_hash(cert: &[u8]) -> Option<Vec<u8>> {
    let (0x30, body, _) = der(cert)? else { return None };
    let (0x30, _tbs, rest) = der(body)? else { return None };
    let (0x30, alg, _) = der(rest)? else { return None };
    let (0x06, oid, _) = der(alg)? else { return None };
    const RSA: &[u8] = &[0x2a, 0x86, 0x48, 0x86, 0xf7, 0x0d, 0x01, 0x01]; // 1.2.840.113549.1.1
    const ECDSA: &[u8] = &[0x2a, 0x86, 0x48, 0xce, 0x3d, 0x04]; // 1.2.840.10045.4
    let bits = match (oid.strip_prefix(RSA), oid.strip_prefix(ECDSA)) {
        (Some([4 | 5 | 11]), _) | (_, Some([1] | [3, 2])) => 256,
        (Some([12]), _) | (_, Some([3, 3])) => 384,
        (Some([13]), _) | (_, Some([3, 4])) => 512,
        _ => return None,
    };
    Some(match bits {
        256 => Sha256::digest(cert).to_vec(),
        384 => Sha384::digest(cert).to_vec(),
        _ => Sha512::digest(cert).to_vec(),
    })
}
