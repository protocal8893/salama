//! Who sent a request: the client's address and http/https, also behind a proxy.

use std::net::{IpAddr, SocketAddr};

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

/// The proxies whose `X-Forwarded-*` headers are believed (`Salama(trusted_proxies=...)`).
/// Anyone else could write any address there.
pub(crate) struct Proxies {
    all: bool,
    nets: Vec<(IpAddr, u8)>,
}

impl Proxies {
    /// "10.0.0.1", "10.0.0.0/8", "::1" or "*"
    pub(crate) fn new(list: &[String]) -> PyResult<Proxies> {
        let mut out = Proxies { all: false, nets: Vec::new() };
        for s in list {
            if s == "*" {
                out.all = true;
                continue;
            }
            let bad = || PyValueError::new_err(format!("trusted_proxies: {s:?} is not an IP address or a network like 10.0.0.0/8"));
            let (ip, bits) = s.split_once('/').map_or((s.as_str(), None), |(a, b)| (a, Some(b)));
            let ip: IpAddr = ip.trim().parse().map_err(|_| bad())?;
            let max = if ip.is_ipv4() { 32 } else { 128 };
            let bits = bits.map_or(Ok(max), |b| b.trim().parse::<u8>()).ok().filter(|b| *b <= max).ok_or_else(bad)?;
            out.nets.push((ip, bits));
        }
        Ok(out)
    }

    fn trusts(&self, ip: IpAddr) -> bool {
        let ip = ip.to_canonical(); // ::ffff:10.0.0.1 is 10.0.0.1
        self.all
            || self.nets.iter().any(|(net, bits)| match (net, ip) {
                (IpAddr::V4(n), IpAddr::V4(i)) => (n.to_bits() ^ i.to_bits()).checked_shr(32 - u32::from(*bits)).unwrap_or(0) == 0,
                (IpAddr::V6(n), IpAddr::V6(i)) => (n.to_bits() ^ i.to_bits()).checked_shr(128 - u32::from(*bits)).unwrap_or(0) == 0,
                _ => false,
            })
    }

    /// (host, port) of the client. In `X-Forwarded-For: client, proxy1, proxy2` every proxy adds the address
    /// it saw at the end, so the client is the last one that is not a trusted proxy.
    pub(crate) fn client(&self, peer: SocketAddr, headers: &[(String, String)]) -> (String, u16) {
        let direct = (peer.ip().to_canonical().to_string(), peer.port());
        if !self.trusts(peer.ip()) {
            return direct;
        }
        let hops: Vec<&str> = headers
            .iter()
            .filter(|(k, _)| k == "x-forwarded-for")
            .flat_map(|(_, v)| v.split(','))
            .map(str::trim)
            .filter(|h| !h.is_empty())
            .collect();
        let hop = hops.iter().rev().find(|h| !address(h).is_some_and(|(ip, _)| self.trusts(ip))).or(hops.first());
        match hop {
            None => direct,
            Some(h) => address(h).map_or_else(|| ((*h).to_owned(), 0), |(ip, port)| (ip.to_string(), port)),
        }
    }

    /// Whether the client came over https (or wss).
    pub(crate) fn secure(&self, peer: SocketAddr, headers: &[(String, String)]) -> bool {
        self.trusts(peer.ip())
            && headers
                .iter()
                .rfind(|(k, _)| k == "x-forwarded-proto")
                .is_some_and(|(_, v)| matches!(v.trim(), "https" | "wss"))
    }
}

/// "1.2.3.4", "1.2.3.4:80", "::1" or "[::1]:80"
fn address(s: &str) -> Option<(IpAddr, u16)> {
    let bare = s.strip_prefix('[').and_then(|s| s.strip_suffix(']')).unwrap_or(s);
    bare.parse().map(|ip| (ip, 0)).ok().or_else(|| s.parse::<SocketAddr>().ok().map(|a| (a.ip(), a.port())))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn client(trusted: &[&str], peer: &str, xff: &[&str]) -> String {
        let p = Proxies::new(&trusted.iter().map(|s| s.to_string()).collect::<Vec<_>>()).unwrap();
        let h: Vec<_> = xff.iter().map(|v| ("x-forwarded-for".to_owned(), v.to_string())).collect();
        let (host, port) = p.client(peer.parse().unwrap(), &h);
        format!("{host} {port}")
    }

    #[test]
    fn forwarded_for() {
        let lo = &["127.0.0.1"][..];
        assert_eq!(client(lo, "127.0.0.1:5", &[]), "127.0.0.1 5");
        assert_eq!(client(lo, "127.0.0.1:5", &["1.2.3.4"]), "1.2.3.4 0");
        assert_eq!(client(lo, "8.8.8.8:5", &["1.2.3.4"]), "8.8.8.8 5"); // not a trusted proxy
        assert_eq!(client(lo, "127.0.0.1:5", &["6.6.6.6, 1.2.3.4"]), "1.2.3.4 0"); // 6.6.6.6 is made up
        assert_eq!(client(&["127.0.0.1", "10.0.0.0/8"], "127.0.0.1:5", &["6.6.6.6", "1.2.3.4, 10.9.9.9"]), "1.2.3.4 0");
        assert_eq!(client(&["127.0.0.1", "10.0.0.0/8"], "127.0.0.1:5", &["10.1.1.1, 10.9.9.9"]), "10.1.1.1 0");
        assert_eq!(client(&["*"], "8.8.8.8:5", &["1.2.3.4, 5.6.7.8"]), "1.2.3.4 0");
        assert_eq!(client(lo, "127.0.0.1:5", &["[2001:db8::1]:99"]), "2001:db8::1 99");
        assert_eq!(client(lo, "127.0.0.1:5", &["unknown"]), "unknown 0");
        assert_eq!(client(lo, "127.0.0.1:5", &[" , "]), "127.0.0.1 5");
        assert_eq!(client(lo, "[::ffff:127.0.0.1]:5", &["1.2.3.4:77"]), "1.2.3.4 77");
        assert_eq!(client(&["0.0.0.0/0"], "8.8.8.8:5", &["1.2.3.4"]), "1.2.3.4 0");
    }

    #[test]
    fn bad_networks() {
        for s in ["localhost", "10.0.0.0/33", "10.0.0.0/x", ""] {
            assert!(Proxies::new(&[s.to_owned()]).is_err(), "{s}");
        }
    }
}
