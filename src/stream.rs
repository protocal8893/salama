//! Streamed responses.
//!
//! 1. `StreamingResponse` (Python generators): the body is a bounded channel. Python writes
//!    chunks with `StreamSink.try_send` (no waiting while there is room) or `send_wait` (an
//!    asyncio future that resolves once the slow client made room: backpressure). When the
//!    client goes away the channel closes and `on_close` cancels the Python side at once.
//!
//! 2. `ProxyStream`: Rust opens the upstream HTTP/1.1 request itself and relays its body to
//!    the client as it arrives; Python is not involved per chunk (no GIL). It tries the next
//!    upstream when one fails before its first byte, stops the upstream request when the client
//!    goes away, and calls one Python function at the end with what happened (usage logging).

use std::sync::{Arc, Mutex};
use std::task::{Context, Poll};
use std::time::{Duration, Instant};

use bytes::{Bytes, BytesMut};
use hyper::body::Frame;
use hyper::header::{HeaderName, HeaderValue, CONTENT_TYPE};
use hyper::{Response, StatusCode};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::sync::{mpsc, oneshot};

use crate::pg::RUNTIME;
use crate::{json_error, Resp, RespBody};

// ------------------------------------------------------------------ the body

/// Response body fed by a channel: hyper takes a chunk when the client can take it.
pub struct ChannelBody {
    rx: mpsc::Receiver<Bytes>,
    _gone: Option<Arc<Gone>>,
}

/// Set when the body is dropped: the response finished or the client went away.
#[derive(Default)]
pub struct Gone {
    flag: std::sync::atomic::AtomicBool,
    notify: tokio::sync::Notify,
    /// the producer failed: end the response with an error (the connection is cut, so the
    /// client sees a truncated body instead of a complete one)
    abort: std::sync::atomic::AtomicBool,
}

impl Gone {
    async fn wait(&self) {
        loop {
            let n = self.notify.notified();
            if self.flag.load(std::sync::atomic::Ordering::Acquire) {
                return;
            }
            n.await;
        }
    }
}

impl Drop for ChannelBody {
    fn drop(&mut self) {
        if let Some(g) = &self._gone {
            g.flag.store(true, std::sync::atomic::Ordering::Release);
            g.notify.notify_waiters();
        }
    }
}

impl hyper::body::Body for ChannelBody {
    type Data = Bytes;
    type Error = std::io::Error;

    fn poll_frame(mut self: std::pin::Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<Result<Frame<Bytes>, std::io::Error>>> {
        match self.rx.poll_recv(cx) {
            Poll::Ready(Some(b)) => Poll::Ready(Some(Ok(Frame::data(b)))),
            Poll::Ready(None) => match &self._gone {
                Some(g) if g.abort.swap(false, std::sync::atomic::Ordering::AcqRel) => {
                    Poll::Ready(Some(Err(std::io::Error::other("the stream failed"))))
                }
                _ => Poll::Ready(None),
            },
            Poll::Pending => Poll::Pending,
        }
    }
}

fn channel_body(rx: mpsc::Receiver<Bytes>, gone: Option<Arc<Gone>>) -> RespBody {
    use http_body_util::BodyExt;
    ChannelBody { rx, _gone: gone }.boxed_unsync()
}

/// A response whose head is known only later (ProxyStream waits for the upstream's answer):
/// `handle` awaits it. Carried in the response's extensions.
pub struct Deferred(pub Mutex<Option<oneshot::Receiver<Resp>>>);

// ------------------------------------------------------------------ Python generators

/// The writing end of a streamed response, given to the Python pump.
#[pyclass(frozen, module = "salama.salama_core")]
pub struct StreamSink {
    tx: Mutex<Option<mpsc::Sender<Bytes>>>,
    gone: Arc<Gone>,
}

impl StreamSink {
    fn sender(&self) -> Option<mpsc::Sender<Bytes>> {
        self.tx.lock().unwrap().clone()
    }
}

#[pymethods]
impl StreamSink {
    /// 0 = sent, 1 = full (wait with send_wait), 2 = the client is gone
    fn try_send(&self, data: &Bound<'_, PyBytes>) -> u8 {
        let Some(tx) = self.sender() else { return 2 };
        match tx.try_send(Bytes::copy_from_slice(data.as_bytes())) {
            Ok(()) => 0,
            Err(mpsc::error::TrySendError::Full(_)) => 1,
            Err(mpsc::error::TrySendError::Closed(_)) => 2,
        }
    }

    /// Sends once there is room, then calls `loop.call_soon_threadsafe(resolve, fut, sent)`.
    fn send_wait(&self, data: &Bound<'_, PyBytes>, event_loop: Py<PyAny>, fut: Py<PyAny>, resolve: Py<PyAny>) {
        let bytes = Bytes::copy_from_slice(data.as_bytes());
        let tx = self.sender();
        RUNTIME.spawn(async move {
            let sent = match tx {
                Some(tx) => tx.send(bytes).await.is_ok(),
                None => false,
            };
            Python::attach(|py| {
                let _ = event_loop.bind(py).call_method1("call_soon_threadsafe", (resolve.bind(py), fut.bind(py), sent));
            });
        });
    }

    /// For sync generators (on their own thread): waits for room without holding the GIL.
    fn blocking_send(&self, py: Python<'_>, data: &Bound<'_, PyBytes>) -> bool {
        let bytes = Bytes::copy_from_slice(data.as_bytes());
        let Some(tx) = self.sender() else { return false };
        py.detach(move || tx.blocking_send(bytes).is_ok())
    }

    /// Calls `loop.call_soon_threadsafe(callback)` once the client is gone (or the stream ended).
    fn on_close(&self, event_loop: Py<PyAny>, callback: Py<PyAny>) {
        let gone = self.gone.clone();
        RUNTIME.spawn(async move {
            gone.wait().await;
            Python::attach(|py| {
                // the loop may be closed at shutdown: nothing left to cancel then
                let _ = event_loop.bind(py).call_method1("call_soon_threadsafe", (callback.bind(py),));
            });
        });
    }

    /// For sync generators: blocks (without the GIL) until the client is gone, or the timeout.
    /// True if the client is gone.
    fn wait_closed(&self, py: Python<'_>, timeout: f64) -> bool {
        let gone = self.gone.clone();
        py.detach(move || {
            RUNTIME.block_on(async move { tokio::time::timeout(Duration::from_secs_f64(timeout.max(0.0)), gone.wait()).await.is_ok() })
        })
    }

    /// True once the client is gone (or the response is over).
    fn is_closed(&self) -> bool {
        self.gone.flag.load(std::sync::atomic::Ordering::Acquire)
    }

    /// The end of the stream (the client gets the rest that is buffered, then the end).
    fn close(&self) {
        self.tx.lock().unwrap().take();
    }

    /// The producer failed: after what is buffered, the connection is cut (not a clean end).
    fn abort(&self) {
        self.gone.abort.store(true, std::sync::atomic::Ordering::Release);
        self.tx.lock().unwrap().take();
    }
}

fn head(status: u16, headers: &Bound<'_, PyAny>, media_type: &str, body: RespBody) -> PyResult<Resp> {
    let mut r = Response::new(body);
    *r.status_mut() = StatusCode::from_u16(status).map_err(|e| PyValueError::new_err(e.to_string()))?;
    r.headers_mut()
        .insert(CONTENT_TYPE, HeaderValue::from_str(media_type).map_err(|e| PyValueError::new_err(e.to_string()))?);
    if let Ok(h) = headers.cast::<PyDict>() {
        for (k, v) in h.iter() {
            let name = HeaderName::from_bytes(k.str()?.to_str()?.as_bytes()).map_err(|e| PyValueError::new_err(e.to_string()))?;
            let value = HeaderValue::from_str(v.str()?.to_str()?).map_err(|e| PyValueError::new_err(e.to_string()))?;
            r.headers_mut().insert(name, value);
        }
    }
    Ok(r)
}

/// `StreamingResponse` returned by a handler: makes the channel, hands the sink to Python
/// (`out._salama_start(sink)` starts the pump) and returns the response with the channel as body.
pub fn encode_streaming(out: &Bound<'_, PyAny>) -> PyResult<Resp> {
    let buffer: usize = out.getattr("buffer")?.extract()?;
    let (tx, rx) = mpsc::channel::<Bytes>(buffer.max(1));
    let py = out.py();
    let gone = Arc::new(Gone::default());
    let sink = Py::new(py, StreamSink { tx: Mutex::new(Some(tx)), gone: gone.clone() })?;
    let status: u16 = out.getattr("status_code")?.extract()?;
    let media_type = crate::with_charset(out.getattr("media_type")?.extract()?);
    let mut r = head(status, &out.getattr("headers")?, &media_type, channel_body(rx, Some(gone)))?;
    for v in crate::cookies_of(out)? {
        r.headers_mut().append(hyper::header::SET_COOKIE, v);
    }
    out.call_method1("_salama_start", (sink,))?;
    Ok(r)
}

// ------------------------------------------------------------------ ProxyStream

struct Upstream {
    host: String,
    port: u16,
    path: String,
    headers: Vec<(String, String)>,
}

fn parse_url(url: &str) -> PyResult<(String, u16, String)> {
    let rest = url.strip_prefix("http://").ok_or_else(|| {
        PyValueError::new_err(format!("ProxyStream relays plain http:// upstreams (got {url:?}); use a Python client for https"))
    })?;
    let (hostport, path) = match rest.find('/') {
        Some(i) => (&rest[..i], &rest[i..]),
        None => (rest, "/"),
    };
    let (host, port) = match hostport.rsplit_once(':') {
        Some((h, p)) => (h.to_owned(), p.parse().map_err(|_| PyValueError::new_err(format!("bad port in {url:?}")))?),
        None => (hostport.to_owned(), 80),
    };
    Ok((host, port, path.to_owned()))
}

#[derive(Default)]
struct Stats {
    upstream: Option<usize>,
    attempts: Vec<String>,
    status: u16,
    bytes: u64,
    events: u64,
    matches: u64,
    first_byte_ms: Option<f64>,
    total_ms: f64,
    outcome: &'static str,
    captured: Vec<u8>,
}

/// The upstream's response head, then the rest of its body as it arrives.
struct Opened {
    status: u16,
    content_type: Option<String>,
    stream: tokio::net::TcpStream,
    leftover: BytesMut,
    framing: Framing,
}

#[derive(Clone, Copy)]
enum Framing {
    Length(u64),
    Chunked,
    UntilClose,
}

async fn open(up: &Upstream, method: &str, body: &[u8], first_byte: Duration) -> Result<Opened, String> {
    let connect = tokio::time::timeout(Duration::from_secs(5), tokio::net::TcpStream::connect((up.host.as_str(), up.port)));
    let mut s = match connect.await {
        Ok(Ok(s)) => s,
        Ok(Err(e)) => return Err(format!("connect: {e}")),
        Err(_) => return Err("connect: timed out".into()),
    };
    let _ = s.set_nodelay(true);
    let mut req = format!("{method} {} HTTP/1.1\r\nHost: {}:{}\r\nConnection: close\r\nContent-Length: {}\r\n", up.path, up.host, up.port, body.len());
    for (k, v) in &up.headers {
        if k.contains(['\r', '\n']) || v.contains(['\r', '\n']) {
            return Err("header with a line break".into());
        }
        req.push_str(k);
        req.push_str(": ");
        req.push_str(v);
        req.push_str("\r\n");
    }
    req.push_str("\r\n");
    let mut out = req.into_bytes();
    out.extend_from_slice(body);
    s.write_all(&out).await.map_err(|e| format!("send: {e}"))?;
    // the response head must come within `first_byte`
    let mut buf = BytesMut::with_capacity(8192);
    let head_end = tokio::time::timeout(first_byte, async {
        loop {
            if let Some(p) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
                return Ok(p + 4);
            }
            if buf.len() > 64 * 1024 {
                return Err("response head too big".to_owned());
            }
            match s.read_buf(&mut buf).await {
                Ok(0) => return Err("closed before answering".to_owned()),
                Ok(_) => {}
                Err(e) => return Err(format!("read: {e}")),
            }
        }
    })
    .await
    .map_err(|_| "no answer in time".to_owned())??;
    let head = String::from_utf8_lossy(&buf[..head_end]).into_owned();
    let mut lines = head.split("\r\n");
    let status: u16 = lines.next().and_then(|l| l.split_whitespace().nth(1)).and_then(|s| s.parse().ok()).ok_or("bad status line")?;
    let mut content_type = None;
    let mut framing = Framing::UntilClose;
    for l in lines {
        let Some((k, v)) = l.split_once(':') else { continue };
        let (k, v) = (k.trim().to_ascii_lowercase(), v.trim());
        match k.as_str() {
            "content-type" => content_type = Some(v.to_owned()),
            "content-length" => framing = Framing::Length(v.parse().map_err(|_| "bad content-length")?),
            "transfer-encoding" if v.to_ascii_lowercase().contains("chunked") => framing = Framing::Chunked,
            _ => {}
        }
    }
    let leftover = buf.split_off(head_end);
    Ok(Opened { status, content_type, stream: s, leftover, framing })
}

/// Decodes `Transfer-Encoding: chunked` as bytes arrive.
#[derive(Default)]
struct Dechunk {
    buf: BytesMut,
    state: ChunkState,
    done: bool,
}

#[derive(Default, Clone, Copy)]
enum ChunkState {
    #[default]
    Size,
    Data(usize),
    Crlf,
}

impl Dechunk {
    fn push(&mut self, data: &[u8], out: &mut BytesMut) -> Result<(), String> {
        self.buf.extend_from_slice(data);
        while !self.done {
            match self.state {
                ChunkState::Size => {
                    let Some(p) = self.buf.windows(2).position(|w| w == b"\r\n") else {
                        return if self.buf.len() > 1024 { Err("bad chunk size".into()) } else { Ok(()) };
                    };
                    let line = std::str::from_utf8(&self.buf[..p]).map_err(|_| "bad chunk size")?;
                    let size = usize::from_str_radix(line.split(';').next().unwrap().trim(), 16).map_err(|_| "bad chunk size")?;
                    let _ = self.buf.split_to(p + 2);
                    if size == 0 {
                        self.done = true; // trailers, if any, are ignored
                    } else {
                        self.state = ChunkState::Data(size);
                    }
                }
                ChunkState::Data(n) => {
                    if self.buf.is_empty() {
                        return Ok(());
                    }
                    let take = n.min(self.buf.len());
                    out.extend_from_slice(&self.buf.split_to(take));
                    self.state = if take < n { ChunkState::Data(n - take) } else { ChunkState::Crlf };
                }
                ChunkState::Crlf => {
                    if self.buf.len() < 2 {
                        return Ok(());
                    }
                    let _ = self.buf.split_to(2);
                    self.state = ChunkState::Size;
                }
            }
        }
        Ok(())
    }
}

struct ProxySpec {
    upstreams: Vec<Upstream>,
    method: String,
    body: Vec<u8>,
    first_byte: Duration,
    idle: Duration,
    total: Option<Duration>,
    capture: usize,
    count: Vec<u8>,
    done_marker: Vec<u8>,
    error_tail: Vec<u8>,
    buffer: usize,
    extra_headers: Vec<(HeaderName, HeaderValue)>,
    on_done: Option<Py<PyAny>>,
}

/// `ProxyStream` returned by a handler: the response is sent once an upstream answered.
pub fn encode_proxy(out: &Bound<'_, PyAny>) -> PyResult<Resp> {
    let mut upstreams = Vec::new();
    for u in out.getattr("upstreams")?.try_iter()? {
        let u = u?;
        let url: String = u.get_item(0)?.extract()?;
        let headers: Vec<(String, String)> = u.get_item(1)?.extract()?;
        let (host, port, path) = parse_url(&url)?;
        upstreams.push(Upstream { host, port, path, headers });
    }
    if upstreams.is_empty() {
        return Err(PyValueError::new_err("ProxyStream needs at least one upstream"));
    }
    let mut extra_headers = Vec::new();
    if let Ok(h) = out.getattr("headers")?.cast::<PyDict>() {
        for (k, v) in h.iter() {
            extra_headers.push((
                HeaderName::from_bytes(k.str()?.to_str()?.as_bytes()).map_err(|e| PyValueError::new_err(e.to_string()))?,
                HeaderValue::from_str(v.str()?.to_str()?).map_err(|e| PyValueError::new_err(e.to_string()))?,
            ));
        }
    }
    extra_headers.extend(crate::cookies_of(out)?.into_iter().map(|v| (hyper::header::SET_COOKIE, v)));
    let total: Option<f64> = out.getattr("timeout")?.extract()?;
    let on_done = out.getattr("on_done")?;
    let spec = ProxySpec {
        upstreams,
        method: out.getattr("method")?.extract()?,
        body: out.getattr("body")?.extract()?,
        first_byte: Duration::from_secs_f64(out.getattr("first_byte_timeout")?.extract()?),
        idle: Duration::from_secs_f64(out.getattr("idle_timeout")?.extract()?),
        total: total.map(Duration::from_secs_f64),
        capture: out.getattr("capture")?.extract()?,
        count: out.getattr("count")?.extract()?,
        error_tail: out.getattr("error_tail")?.extract()?,
        done_marker: out.getattr("done_marker")?.extract()?,
        buffer: out.getattr("buffer")?.extract()?,
        extra_headers,
        on_done: if on_done.is_none() { None } else { Some(on_done.unbind()) },
    };
    let (tx, rx) = oneshot::channel::<Resp>();
    RUNTIME.spawn(proxy(spec, tx));
    let mut r = Response::new(crate::full(Bytes::new()));
    r.extensions_mut().insert(Arc::new(Deferred(Mutex::new(Some(rx)))));
    Ok(r)
}

async fn proxy(spec: ProxySpec, respond: oneshot::Sender<Resp>) {
    let t0 = Instant::now();
    let mut st = Stats::default();
    // 1. the first upstream that answers (before any byte went to the client, trying the next is safe)
    let mut opened = None;
    for (i, up) in spec.upstreams.iter().enumerate() {
        match open(up, &spec.method, &spec.body, spec.first_byte).await {
            Ok(o) if o.status < 500 => {
                st.upstream = Some(i);
                opened = Some(o);
                break;
            }
            Ok(o) => st.attempts.push(format!("{}:{} answered {}", up.host, up.port, o.status)),
            Err(e) => st.attempts.push(format!("{}:{} {e}", up.host, up.port)),
        }
    }
    let Some(mut o) = opened else {
        st.outcome = "upstream_failed";
        st.status = 502;
        st.total_ms = t0.elapsed().as_secs_f64() * 1e3;
        let _ = respond.send(json_error(StatusCode::BAD_GATEWAY, "upstream unavailable"));
        done(&spec, st);
        return;
    };
    st.status = o.status;
    let (tx, rx) = mpsc::channel::<Bytes>(spec.buffer.max(1));
    let gone = Arc::new(Gone::default());
    let mut r = Response::new(channel_body(rx, Some(gone.clone())));
    *r.status_mut() = StatusCode::from_u16(o.status).unwrap_or(StatusCode::BAD_GATEWAY);
    let ct = o.content_type.clone().unwrap_or_else(|| "application/octet-stream".into());
    if let Ok(v) = HeaderValue::from_str(&ct) {
        r.headers_mut().insert(CONTENT_TYPE, v);
    }
    for (k, v) in &spec.extra_headers {
        if k == hyper::header::SET_COOKIE {
            r.headers_mut().append(k.clone(), v.clone());
        } else {
            r.headers_mut().insert(k.clone(), v.clone());
        }
    }
    if respond.send(r).is_err() {
        st.outcome = "client_gone";
        done(&spec, st);
        return;
    }
    // 2. relay
    let deadline = spec.total.map(|t| t0 + t);
    let mut dechunk = Dechunk::default();
    let mut left = match o.framing {
        Framing::Length(n) => Some(n.saturating_sub(o.leftover.len() as u64)),
        _ => None,
    };
    let mut pending = std::mem::take(&mut o.leftover);
    let mut tmp = BytesMut::with_capacity(16 * 1024);
    // counting across chunk boundaries: the last bytes of the previous chunk come first
    let ev_pat: &[u8] = b"\n\n";
    let mut ev_tail: Vec<u8> = Vec::new();
    let mut pat_tail: Vec<u8> = Vec::new();
    let mut done_tail: Vec<u8> = Vec::new();
    let mut saw_done = false;
    st.outcome = "completed";
    loop {
        // forward what we have
        if !pending.is_empty() {
            let mut data = BytesMut::new();
            match o.framing {
                Framing::Chunked => {
                    if let Err(e) = dechunk.push(&pending, &mut data) {
                        st.outcome = "upstream_error";
                        st.attempts.push(e);
                        break;
                    }
                }
                _ => data = pending.clone(),
            }
            pending.clear();
            if !data.is_empty() {
                if st.first_byte_ms.is_none() {
                    st.first_byte_ms = Some(t0.elapsed().as_secs_f64() * 1e3);
                }
                st.bytes += data.len() as u64;
                st.events += count_in(&mut ev_tail, &data, ev_pat);
                if !spec.count.is_empty() {
                    st.matches += count_in(&mut pat_tail, &data, &spec.count);
                }
                if !spec.done_marker.is_empty() && !saw_done {
                    saw_done = count_in(&mut done_tail, &data, &spec.done_marker) > 0;
                }
                if st.captured.len() < spec.capture {
                    let n = (spec.capture - st.captured.len()).min(data.len());
                    st.captured.extend_from_slice(&data[..n]);
                }
                // backpressure: wait for the client; stop if it is gone
                if tx.send(data.freeze()).await.is_err() {
                    st.outcome = "client_gone";
                    break;
                }
            }
        }
        if dechunk.done || left == Some(0) {
            break;
        }
        let wait = match deadline {
            Some(d) => spec.idle.min(d.saturating_duration_since(Instant::now())),
            None => spec.idle,
        };
        tmp.clear();
        let read = tokio::select! {
            r = tokio::time::timeout(wait, o.stream.read_buf(&mut tmp)) => r,
            _ = tx.closed() => { st.outcome = "client_gone"; break; }
        };
        match read {
            Err(_) => {
                st.outcome = if deadline.is_some_and(|d| Instant::now() >= d) { "timeout" } else { "upstream_stalled" };
                break;
            }
            Ok(Err(e)) => {
                st.outcome = "upstream_error";
                st.attempts.push(e.to_string());
                break;
            }
            Ok(Ok(0)) => {
                if matches!(o.framing, Framing::Chunked) || left.is_some_and(|n| n > 0) {
                    st.outcome = "upstream_error";
                    st.attempts.push("upstream closed mid-stream".into());
                }
                break;
            }
            Ok(Ok(n)) => {
                if let Some(l) = left.as_mut() {
                    *l = l.saturating_sub(n as u64);
                }
                pending.extend_from_slice(&tmp);
            }
        }
    }
    // the client hung up after the answer's last event (before the upstream's end of body)
    if saw_done && st.outcome == "client_gone" {
        st.outcome = "completed";
    }
    // dropping the upstream connection stops it generating
    drop(o.stream);
    if matches!(st.outcome, "upstream_stalled" | "upstream_error" | "timeout") {
        // the answer is cut short: say so (error_tail) or cut the connection
        if spec.error_tail.is_empty() || tx.send(Bytes::from(spec.error_tail.clone())).await.is_err() {
            gone.abort.store(true, std::sync::atomic::Ordering::Release);
        }
    }
    drop(tx);
    st.total_ms = t0.elapsed().as_secs_f64() * 1e3;
    done(&spec, st);
}

/// on_done(stats: dict, captured: bytes | None) with the GIL, once.
fn done(spec: &ProxySpec, st: Stats) {
    let Some(cb) = &spec.on_done else { return };
    Python::attach(|py| {
        let run = || -> PyResult<()> {
            let d = PyDict::new(py);
            d.set_item("upstream", st.upstream)?;
            d.set_item("attempts", st.attempts)?;
            d.set_item("status", st.status)?;
            d.set_item("bytes", st.bytes)?;
            d.set_item("events", st.events)?;
            d.set_item("matches", st.matches)?;
            d.set_item("first_byte_ms", st.first_byte_ms)?;
            d.set_item("total_ms", st.total_ms)?;
            d.set_item("outcome", st.outcome)?;
            let cap = if spec.capture > 0 { Some(PyBytes::new(py, &st.captured)) } else { None };
            cb.bind(py).call1((d, cap))?;
            Ok(())
        };
        if let Err(e) = run() {
            e.print(py);
        }
    });
}

/// Occurrences of `pat` in `tail + data` that end inside `data`; keeps the last bytes in `tail`.
fn count_in(tail: &mut Vec<u8>, data: &[u8], pat: &[u8]) -> u64 {
    let keep = pat.len().saturating_sub(1);
    let mut joined = std::mem::take(tail);
    let skip = joined.len();
    joined.extend_from_slice(data);
    let n = joined.windows(pat.len()).enumerate().filter(|(i, w)| *w == pat && i + pat.len() > skip).count() as u64;
    let from = joined.len().saturating_sub(keep);
    *tail = joined[from..].to_vec();
    n
}
