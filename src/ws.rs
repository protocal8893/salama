//! WebSockets (RFC 6455) on top of hyper's HTTP/1.1 upgrade.
//!
//! The handler is a Python coroutine; Rust owns the socket. Incoming messages wait in a small
//! inbox (when it is full Rust stops reading, so a fast sender is slowed by TCP, not by memory).
//! Outgoing frames go through a bounded queue per connection; when a client reads too slowly
//! the route's policy decides: wait (backpressure), drop the message, or close the connection.
//! Rust answers pings, sends its own, and closes connections that stay silent too long.
//!
//! Topics: `publish(topic, data)` encodes the frame once and hands it to every subscriber's
//! queue in Rust, without the GIL, so one Python call reaches thousands of clients.

use std::collections::{HashMap, VecDeque};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, RwLock, Weak};
use std::time::{Duration, Instant};

use bytes::{BufMut, Bytes, BytesMut};
use hyper::header::{HeaderValue, CONNECTION, UPGRADE};
use hyper::{Response, StatusCode};
use hyper_util::rt::TokioIo;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyString, PyTuple};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

pub static WS_METHOD: std::sync::LazyLock<hyper::Method> =
    std::sync::LazyLock::new(|| hyper::Method::from_bytes(b"WEBSOCKET").unwrap());
use tokio::sync::{mpsc, oneshot, Notify};

use crate::pg::RUNTIME;
use crate::Resp;

/// Per-route settings (`@app.websocket(path, ...)`).
#[derive(Clone)]
pub struct WsCfg {
    pub max_message: usize,
    pub queue: usize,
    pub slow: Slow,
    pub ping_interval: Option<Duration>,
    pub idle_timeout: Option<Duration>,
    pub origins: Vec<String>,
    pub inbox: usize,
}

#[derive(Clone, Copy, PartialEq)]
pub enum Slow {
    Wait,
    Drop,
    Close,
}

pub type WsCfgSpec = (usize, usize, String, f64, f64, Vec<String>, usize);

pub fn cfg_from_spec(s: WsCfgSpec) -> PyResult<WsCfg> {
    let slow = match s.2.as_str() {
        "wait" => Slow::Wait,
        "drop" => Slow::Drop,
        "close" => Slow::Close,
        o => return Err(PyValueError::new_err(format!("slow={o:?}: use 'wait', 'drop' or 'close'"))),
    };
    let dur = |x: f64| if x > 0.0 { Some(Duration::from_secs_f64(x)) } else { None };
    Ok(WsCfg {
        max_message: s.0.max(125),
        queue: s.1.max(1),
        slow,
        ping_interval: dur(s.3),
        idle_timeout: dur(s.4),
        origins: s.5.into_iter().map(|o| o.to_ascii_lowercase()).collect(),
        inbox: s.6.max(1),
    })
}

enum Msg {
    Text(String),
    Binary(Vec<u8>),
    Close(u16, String),
}

enum Decision {
    Accept(Option<String>),
    Reject(u16),
}

static NEXT_ID: AtomicU64 = AtomicU64::new(1);
/// open WebSocket connections (limited by the app's max_connections, apart from HTTP ones)
static OPEN: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);
static ACCEPTED: AtomicU64 = AtomicU64::new(0);
static DROPPED: AtomicU64 = AtomicU64::new(0);

/// (open connections, accepted since start, messages dropped for slow clients)
#[pyfunction]
pub fn ws_stats() -> (usize, u64, u64) {
    (OPEN.load(Ordering::Relaxed), ACCEPTED.load(Ordering::Relaxed), DROPPED.load(Ordering::Relaxed))
}

pub struct WsShared {
    id: u64,
    cfg: WsCfg,
    inbox: Mutex<VecDeque<Msg>>,
    /// the reader waits here when the inbox is full
    room: Notify,
    waiter: Mutex<Option<(Py<PyAny>, Py<PyAny>, Py<PyAny>)>>,
    out: Mutex<Option<mpsc::Sender<Bytes>>>,
    out_rx: Mutex<Option<mpsc::Receiver<Bytes>>>,
    decision: Mutex<Option<oneshot::Sender<Decision>>>,
    closed: AtomicBool,
    /// a close frame was sent (no more data frames)
    close_sent: AtomicBool,
    topics: Mutex<Vec<String>>,
    pub dropped: AtomicU64,
}

impl WsShared {
    fn new(cfg: WsCfg) -> (Arc<WsShared>, oneshot::Receiver<Decision>) {
        let (tx, rx) = mpsc::channel(cfg.queue);
        let (dtx, drx) = oneshot::channel();
        let sh = Arc::new(WsShared {
            id: NEXT_ID.fetch_add(1, Ordering::Relaxed),
            cfg,
            inbox: Mutex::new(VecDeque::new()),
            room: Notify::new(),
            waiter: Mutex::new(None),
            out: Mutex::new(Some(tx)),
            out_rx: Mutex::new(Some(rx)),
            decision: Mutex::new(Some(dtx)),
            closed: AtomicBool::new(false),
            close_sent: AtomicBool::new(false),
            topics: Mutex::new(Vec::new()),
            dropped: AtomicU64::new(0),
        });
        (sh, drx)
    }

    fn push(&self, m: Msg) {
        self.inbox.lock().unwrap().push_back(m);
        self.wake();
    }

    fn wake(&self) {
        let w = self.waiter.lock().unwrap().take();
        if let Some((event_loop, fut, resolve)) = w {
            Python::attach(|py| {
                let _ = event_loop.bind(py).call_method1("call_soon_threadsafe", (resolve.bind(py), fut.bind(py), true));
            });
        }
    }

    fn sender(&self) -> Option<mpsc::Sender<Bytes>> {
        self.out.lock().unwrap().clone()
    }

    /// 0 queued, 1 queue full, 2 closed, 3 dropped (slow client), 4 closed for being slow
    fn offer(&self, frame: Bytes) -> u8 {
        if self.close_sent.load(Ordering::Acquire) {
            return 2;
        }
        let Some(tx) = self.sender() else { return 2 };
        match tx.try_send(frame) {
            Ok(()) => 0,
            Err(mpsc::error::TrySendError::Closed(_)) => 2,
            Err(mpsc::error::TrySendError::Full(_)) => match self.cfg.slow {
                Slow::Wait => 1,
                Slow::Drop => {
                    self.dropped.fetch_add(1, Ordering::Relaxed);
                    DROPPED.fetch_add(1, Ordering::Relaxed);
                    3
                }
                Slow::Close => {
                    self.shutdown(1008, "too slow");
                    4
                }
            },
        }
    }

    /// Sends a close frame (best effort) and ends the connection.
    fn shutdown(&self, code: u16, reason: &str) {
        if self.close_sent.swap(true, Ordering::AcqRel) {
            return;
        }
        let tx = self.out.lock().unwrap().take();
        if let Some(tx) = tx {
            // a full queue: the close frame cannot wait behind it; the writer ends anyway
            let _ = tx.try_send(close_frame(code, reason));
        }
    }

    fn finish(&self, code: u16, reason: &str) {
        if !self.closed.swap(true, Ordering::AcqRel) {
            self.push(Msg::Close(code, reason.to_owned()));
        }
        self.room.notify_waiters();
        unsubscribe_all(self);
    }
}

// ------------------------------------------------------------------ frames

fn frame(opcode: u8, payload: &[u8]) -> Bytes {
    let mut b = BytesMut::with_capacity(payload.len() + 10);
    b.put_u8(0x80 | opcode);
    let n = payload.len();
    if n < 126 {
        b.put_u8(n as u8);
    } else if n < 65536 {
        b.put_u8(126);
        b.put_u16(n as u16);
    } else {
        b.put_u8(127);
        b.put_u64(n as u64);
    }
    b.extend_from_slice(payload);
    b.freeze()
}

fn close_frame(code: u16, reason: &str) -> Bytes {
    let mut p = Vec::with_capacity(2 + reason.len());
    p.extend_from_slice(&code.to_be_bytes());
    let mut r = reason;
    while r.len() > 123 {
        let mut cut = 123;
        while !r.is_char_boundary(cut) {
            cut -= 1;
        }
        r = &r[..cut];
    }
    p.extend_from_slice(r.as_bytes());
    frame(0x8, &p)
}

pub fn accept_key(key: &str) -> String {
    use base64::Engine;
    let mut h = sha1_smol::Sha1::new();
    h.update(key.trim().as_bytes());
    h.update(b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11");
    base64::engine::general_purpose::STANDARD.encode(h.digest().bytes())
}

// ------------------------------------------------------------------ the handshake

/// Checks the upgrade request. Err: the response to send instead.
pub fn check_request(req: &hyper::Request<hyper::body::Incoming>, cfg: &WsCfg, max_open: usize) -> Result<String, Resp> {
    let h = req.headers();
    let has = |name: hyper::header::HeaderName, token: &str| {
        h.get_all(name).iter().any(|v| v.to_str().is_ok_and(|s| s.split(',').any(|t| t.trim().eq_ignore_ascii_case(token))))
    };
    if req.method() != hyper::Method::GET || !has(UPGRADE, "websocket") || !has(CONNECTION, "upgrade") {
        return Err(crate::json_error(StatusCode::BAD_REQUEST, "WebSocket upgrade expected"));
    }
    if h.get("sec-websocket-version").and_then(|v| v.to_str().ok()) != Some("13") {
        let mut r = crate::json_error(StatusCode::UPGRADE_REQUIRED, "WebSocket version 13 required");
        r.headers_mut().insert("sec-websocket-version", HeaderValue::from_static("13"));
        return Err(r);
    }
    let Some(key) = h.get("sec-websocket-key").and_then(|v| v.to_str().ok()).map(str::to_owned) else {
        return Err(crate::json_error(StatusCode::BAD_REQUEST, "Sec-WebSocket-Key missing"));
    };
    if OPEN.load(Ordering::Relaxed) >= max_open {
        return Err(crate::json_error(StatusCode::SERVICE_UNAVAILABLE, "Too many WebSocket connections"));
    }
    if !cfg.origins.is_empty() {
        let origin = h.get("origin").and_then(|v| v.to_str().ok()).unwrap_or("").to_ascii_lowercase();
        if !cfg.origins.iter().any(|o| o == "*" || *o == origin) {
            return Err(crate::json_error(StatusCode::FORBIDDEN, "Origin not allowed"));
        }
    }
    Ok(key)
}

pub fn new_conn(cfg: WsCfg) -> (Arc<WsShared>, WsPending) {
    let (sh, drx) = WsShared::new(cfg);
    (sh.clone(), WsPending { sh, decision: drx })
}

pub struct WsPending {
    sh: Arc<WsShared>,
    decision: oneshot::Receiver<Decision>,
}

/// Waits for the handler to accept (or to finish / refuse first). Returns the response to send.
pub async fn handshake(
    p: WsPending,
    key: String,
    on_upgrade: hyper::upgrade::OnUpgrade,
    handler_done: oneshot::Receiver<Resp>,
) -> Resp {
    let WsPending { sh, decision } = p;
    let mut handler_done = handler_done;
    let d = tokio::select! {
        // an accept made just before the handler returned still counts
        biased;
        d = decision => d.ok(),
        r = &mut handler_done => {
            // finished (or failed) without accepting: its error, or 403 like Starlette
            sh.closed.store(true, Ordering::Release);
            return match r {
                Ok(r) if r.status().is_client_error() || r.status().is_server_error() => r,
                _ => crate::json_error(StatusCode::FORBIDDEN, "WebSocket not accepted"),
            };
        }
    };
    match d {
        Some(Decision::Accept(proto)) => {
            let mut r = Response::new(crate::full(Bytes::new()));
            *r.status_mut() = StatusCode::SWITCHING_PROTOCOLS;
            let h = r.headers_mut();
            h.insert(UPGRADE, HeaderValue::from_static("websocket"));
            h.insert(CONNECTION, HeaderValue::from_static("Upgrade"));
            if let Ok(v) = HeaderValue::from_str(&accept_key(&key)) {
                h.insert("sec-websocket-accept", v);
            }
            if let Some(v) = proto.and_then(|p| HeaderValue::from_str(&p).ok()) {
                h.insert("sec-websocket-protocol", v);
            }
            let sh2 = sh.clone();
            OPEN.fetch_add(1, Ordering::Relaxed);
            ACCEPTED.fetch_add(1, Ordering::Relaxed);
            ensure_fanout();
            tokio::spawn(async move {
                match on_upgrade.await {
                    Ok(up) => run(sh2, TokioIo::new(up)).await,
                    Err(_) => sh2.finish(1006, "upgrade failed"),
                }
                OPEN.fetch_sub(1, Ordering::Relaxed);
            });
            // the handler ended: close the connection (1000, or 1011 if it failed)
            tokio::spawn(async move {
                let failed = match handler_done.await {
                    Ok(r) => r.status().is_server_error(),
                    Err(_) => true,
                };
                handler_finished(&sh, failed);
            });
            r
        }
        Some(Decision::Reject(code)) => {
            sh.closed.store(true, Ordering::Release);
            let _ = code;
            crate::json_error(StatusCode::FORBIDDEN, "WebSocket closed before accept")
        }
        None => {
            sh.closed.store(true, Ordering::Release);
            crate::json_error(StatusCode::FORBIDDEN, "WebSocket not accepted")
        }
    }
}

/// After the handler finishes: close an accepted connection that is still open.
pub fn handler_finished(sh: &WsShared, failed: bool) {
    if failed {
        sh.shutdown(1011, "server error");
    } else {
        sh.shutdown(1000, "");
    }
}

// ------------------------------------------------------------------ the connection

async fn run<T>(sh: Arc<WsShared>, io: T)
where
    T: tokio::io::AsyncRead + tokio::io::AsyncWrite + Unpin + Send + 'static,
{
    let (mut rd, mut wr) = tokio::io::split(io);
    let Some(mut out_rx) = sh.out_rx.lock().unwrap().take() else { return };
    let last_seen = Arc::new(Mutex::new(Instant::now()));
    // writer: queued frames, plus pings
    let wsh = sh.clone();
    let seen = last_seen.clone();
    let writer = tokio::spawn(async move {
        // the timer sends pings and checks idleness (with pings off: only checks, twice per idle_timeout)
        let send_pings = wsh.cfg.ping_interval.is_some();
        let tick = wsh.cfg.ping_interval.or(wsh.cfg.idle_timeout.map(|d| d / 2));
        let mut ping = tick.map(|d| tokio::time::interval_at(tokio::time::Instant::now() + d, d));
        loop {
            let next = async {
                match ping.as_mut() {
                    Some(p) => {
                        p.tick().await;
                    }
                    None => std::future::pending::<()>().await,
                }
            };
            tokio::select! {
                f = out_rx.recv() => match f {
                    Some(f) => {
                        let is_close = f.first().is_some_and(|b| b & 0x0f == 0x8);
                        // write what else is queued too, in one go
                        let mut buf = BytesMut::from(&f[..]);
                        let mut last_close = is_close;
                        while !last_close && buf.len() < 256 * 1024 {
                            match out_rx.try_recv() {
                                Ok(f2) => {
                                    last_close = f2.first().is_some_and(|b| b & 0x0f == 0x8);
                                    buf.extend_from_slice(&f2);
                                }
                                Err(_) => break,
                            }
                        }
                        if wr.write_all(&buf).await.is_err() {
                            break;
                        }
                        if last_close {
                            let _ = wr.flush().await;
                            // give the client a moment to answer the close, then end
                            tokio::time::sleep(Duration::from_millis(50)).await;
                            break;
                        }
                    }
                    None => break,
                },
                _ = next => {
                    if let Some(idle) = wsh.cfg.idle_timeout {
                        if seen.lock().unwrap().elapsed() > idle {
                            wsh.shutdown(1001, "idle timeout");
                            continue;
                        }
                    }
                    if send_pings && wr.write_all(&frame(0x9, b"")).await.is_err() {
                        break;
                    }
                }
            }
        }
        let _ = wr.shutdown().await;
    });
    let (code, reason) = read_loop(&sh, &mut rd, &last_seen).await;
    sh.finish(code, &reason);
    // the reader ended: make the writer end too (after a close frame if there is room)
    sh.shutdown(if code == 1006 { 1000 } else { code }, "");
    let _ = tokio::time::timeout(Duration::from_secs(2), writer).await;
}

async fn read_loop<R: tokio::io::AsyncRead + Unpin>(sh: &WsShared, rd: &mut R, seen: &Mutex<Instant>) -> (u16, String) {
    let mut buf = BytesMut::with_capacity(4096);
    let mut message: Vec<u8> = Vec::new();
    let mut message_op: u8 = 0;
    loop {
        // backpressure: the handler is behind, stop reading until it catches up
        loop {
            let n = sh.room.notified();
            if sh.inbox.lock().unwrap().len() < sh.cfg.inbox || sh.closed.load(Ordering::Acquire) {
                break;
            }
            n.await;
        }
        if sh.closed.load(Ordering::Acquire) {
            return (1000, String::new());
        }
        // one frame
        let (fin, op, payload) = match read_frame(rd, &mut buf, sh.cfg.max_message).await {
            Ok(f) => f,
            Err(FrameError::Closed) => return (1006, String::new()),
            Err(FrameError::TooBig) => {
                sh.shutdown(1009, "message too big");
                return (1009, "message too big".into());
            }
            Err(FrameError::Protocol(m)) => {
                sh.shutdown(1002, m);
                return (1002, m.into());
            }
        };
        *seen.lock().unwrap() = Instant::now();
        match op {
            0x9 => {
                // ping: answer with the same payload
                if let Some(tx) = sh.sender() {
                    let _ = tx.try_send(frame(0xA, &payload));
                }
            }
            0xA => {}
            0x8 => {
                let code = if payload.len() >= 2 { u16::from_be_bytes([payload[0], payload[1]]) } else { 1005 };
                let reason = String::from_utf8_lossy(payload.get(2..).unwrap_or(&[])).into_owned();
                sh.shutdown(if code == 1005 { 1000 } else { code }, "");
                return (code, reason);
            }
            0x1 | 0x2 | 0x0 => {
                if op != 0 {
                    if !message.is_empty() || message_op != 0 {
                        sh.shutdown(1002, "expected a continuation frame");
                        return (1002, "protocol error".into());
                    }
                    message_op = op;
                } else if message_op == 0 {
                    sh.shutdown(1002, "unexpected continuation frame");
                    return (1002, "protocol error".into());
                }
                if message.len() + payload.len() > sh.cfg.max_message {
                    sh.shutdown(1009, "message too big");
                    return (1009, "message too big".into());
                }
                if fin && message.is_empty() {
                    if !deliver(sh, message_op, payload) {
                        return (1007, "invalid UTF-8".into());
                    }
                    message_op = 0;
                } else {
                    message.extend_from_slice(&payload);
                    if fin {
                        if !deliver(sh, message_op, std::mem::take(&mut message)) {
                            return (1007, "invalid UTF-8".into());
                        }
                        message_op = 0;
                    }
                }
            }
            _ => {
                sh.shutdown(1002, "unknown opcode");
                return (1002, "protocol error".into());
            }
        }
    }
}

fn deliver(sh: &WsShared, op: u8, payload: Vec<u8>) -> bool {
    if op == 0x1 {
        match String::from_utf8(payload) {
            Ok(s) => sh.push(Msg::Text(s)),
            Err(_) => {
                sh.shutdown(1007, "invalid UTF-8");
                return false;
            }
        }
    } else {
        sh.push(Msg::Binary(payload));
    }
    true
}

enum FrameError {
    Closed,
    TooBig,
    Protocol(&'static str),
}

async fn fill<R: tokio::io::AsyncRead + Unpin>(rd: &mut R, buf: &mut BytesMut, n: usize) -> Result<(), FrameError> {
    while buf.len() < n {
        match rd.read_buf(buf).await {
            Ok(0) | Err(_) => return Err(FrameError::Closed),
            Ok(_) => {}
        }
    }
    Ok(())
}

async fn read_frame<R: tokio::io::AsyncRead + Unpin>(
    rd: &mut R,
    buf: &mut BytesMut,
    max: usize,
) -> Result<(bool, u8, Vec<u8>), FrameError> {
    fill(rd, buf, 2).await?;
    let b0 = buf[0];
    let b1 = buf[1];
    if b0 & 0x70 != 0 {
        return Err(FrameError::Protocol("reserved bits set"));
    }
    let fin = b0 & 0x80 != 0;
    let op = b0 & 0x0f;
    let masked = b1 & 0x80 != 0;
    if !masked {
        return Err(FrameError::Protocol("client frames must be masked"));
    }
    let mut len = (b1 & 0x7f) as u64;
    let mut at = 2;
    if len == 126 {
        fill(rd, buf, 4).await?;
        len = u16::from_be_bytes([buf[2], buf[3]]) as u64;
        at = 4;
    } else if len == 127 {
        fill(rd, buf, 10).await?;
        len = u64::from_be_bytes(buf[2..10].try_into().unwrap());
        at = 10;
    }
    if op >= 0x8 && (len > 125 || !fin) {
        return Err(FrameError::Protocol("bad control frame"));
    }
    if len > max as u64 {
        return Err(FrameError::TooBig);
    }
    let len = len as usize;
    fill(rd, buf, at + 4 + len).await?;
    let mask = [buf[at], buf[at + 1], buf[at + 2], buf[at + 3]];
    let start = at + 4;
    let mut payload = buf[start..start + len].to_vec();
    for (i, b) in payload.iter_mut().enumerate() {
        *b ^= mask[i & 3];
    }
    let _ = buf.split_to(start + len);
    Ok((fin, op, payload))
}

// ------------------------------------------------------------------ topics

type Subs = HashMap<String, Vec<(u64, Weak<WsShared>)>>;

static TOPICS: std::sync::LazyLock<RwLock<Subs>> = std::sync::LazyLock::new(|| RwLock::new(HashMap::new()));

fn unsubscribe_all(sh: &WsShared) {
    let topics = std::mem::take(&mut *sh.topics.lock().unwrap());
    if topics.is_empty() {
        return;
    }
    let mut t = TOPICS.write().unwrap();
    for topic in topics {
        if let Some(v) = t.get_mut(&topic) {
            v.retain(|(id, _)| *id != sh.id);
            if v.is_empty() {
                t.remove(&topic);
            }
        }
    }
}

type Publication = (String, Bytes, Option<u64>);

/// The fan-out task's inbox. publish() only hands the message over (one wake-up) and returns;
/// the task, on the server's runtime, puts it in every subscriber's queue, so the Python thread
/// never spends its time waking thousands of writer tasks. One task keeps the messages of a
/// topic in order.
static FANOUT: Mutex<Option<mpsc::UnboundedSender<Publication>>> = Mutex::new(None);

/// Starts the fan-out task on the current runtime if there is none (called on each accept).
fn ensure_fanout() {
    let mut f = FANOUT.lock().unwrap();
    if f.as_ref().is_some_and(|tx| !tx.is_closed()) {
        return;
    }
    let (tx, mut rx) = mpsc::unbounded_channel::<Publication>();
    tokio::spawn(async move {
        while let Some((topic, frame, skip)) = rx.recv().await {
            publish_frame(&topic, frame, skip);
        }
    });
    *f = Some(tx);
}

/// Hands a message to the fan-out task. Returns how many subscribers it will go to.
pub fn publish_async(topic: String, f: Bytes, skip: Option<u64>) -> usize {
    let n = match TOPICS.read().unwrap().get(&topic) {
        Some(v) => v.iter().filter(|(id, _)| Some(*id) != skip).count(),
        None => return 0,
    };
    let tx = FANOUT.lock().unwrap().clone();
    match tx {
        Some(tx) => {
            if let Err(e) = tx.send((topic, f, skip)) {
                // the runtime that ran the task is gone (server restarted): do it here
                let (topic, f, skip) = e.0;
                publish_frame(&topic, f, skip);
            }
        }
        None => {
            publish_frame(&topic, f, skip);
        }
    }
    n
}

/// Sends one message to every subscriber of `topic`, in Rust. Returns (delivered, dropped/closed).
pub fn publish_frame(topic: &str, f: Bytes, skip: Option<u64>) -> (usize, usize) {
    let subs: Vec<(u64, Weak<WsShared>)> = match TOPICS.read().unwrap().get(topic) {
        Some(v) => v.clone(),
        None => return (0, 0),
    };
    let mut ok = 0;
    let mut missed = 0;
    for (id, w) in subs {
        if Some(id) == skip {
            continue;
        }
        let Some(sh) = w.upgrade() else { continue };
        // a "wait" subscriber that is full is treated like "drop": publish never blocks
        match sh.offer(f.clone()) {
            0 => ok += 1,
            1 => {
                sh.dropped.fetch_add(1, Ordering::Relaxed);
                DROPPED.fetch_add(1, Ordering::Relaxed);
                missed += 1
            }
            _ => missed += 1,
        }
    }
    (ok, missed)
}

#[pyfunction]
#[pyo3(signature = (topic, data, text = true))]
pub fn ws_publish(py: Python<'_>, topic: &str, data: &Bound<'_, PyAny>, text: bool) -> PyResult<usize> {
    let payload: Vec<u8> = if let Ok(s) = data.cast::<PyString>() {
        s.to_str()?.as_bytes().to_vec()
    } else {
        data.cast::<PyBytes>()?.as_bytes().to_vec()
    };
    let f = frame(if text { 0x1 } else { 0x2 }, &payload);
    let topic = topic.to_owned();
    Ok(py.detach(move || publish_async(topic, f, None)))
}

#[pyfunction]
pub fn ws_topic_sizes() -> Vec<(String, usize)> {
    TOPICS.read().unwrap().iter().map(|(k, v)| (k.clone(), v.len())).collect()
}

// ------------------------------------------------------------------ the Python side

#[pyclass(frozen, module = "salama.salama_core")]
pub struct WsConn {
    pub sh: Arc<WsShared>,
}

#[pymethods]
impl WsConn {
    #[pyo3(signature = (subprotocol = None))]
    fn accept(&self, subprotocol: Option<String>) -> bool {
        match self.sh.decision.lock().unwrap().take() {
            Some(tx) => tx.send(Decision::Accept(subprotocol)).is_ok(),
            None => false,
        }
    }

    /// Before accept: refuse the connection (403). After: close it with `code`.
    #[pyo3(signature = (code = 1000, reason = String::new()))]
    fn close(&self, code: u16, reason: String) {
        if let Some(tx) = self.sh.decision.lock().unwrap().take() {
            let _ = tx.send(Decision::Reject(code));
            return;
        }
        self.sh.shutdown(code, &reason);
    }

    /// The next message: ("text", str) / ("bytes", bytes) / ("close", (code, reason)), or None.
    fn try_recv<'py>(&self, py: Python<'py>) -> PyResult<Option<Bound<'py, PyTuple>>> {
        let m = self.sh.inbox.lock().unwrap().pop_front();
        let Some(m) = m else { return Ok(None) };
        self.sh.room.notify_waiters();
        Ok(Some(match m {
            Msg::Text(s) => PyTuple::new(py, [PyString::new(py, "text").into_any(), PyString::new(py, &s).into_any()])?,
            Msg::Binary(b) => PyTuple::new(py, [PyString::new(py, "bytes").into_any(), PyBytes::new(py, &b).into_any()])?,
            Msg::Close(code, reason) => {
                // stays readable: every later receive sees the close too
                self.sh.inbox.lock().unwrap().push_front(Msg::Close(code, reason.clone()));
                PyTuple::new(py, [PyString::new(py, "close").into_any(), (code, reason).into_pyobject(py)?.into_any()])?
            }
        }))
    }

    /// Calls `loop.call_soon_threadsafe(resolve, fut, True)` once a message is there.
    fn wait_recv(&self, event_loop: Py<PyAny>, fut: Py<PyAny>, resolve: Py<PyAny>) {
        *self.sh.waiter.lock().unwrap() = Some((event_loop, fut, resolve));
        if !self.sh.inbox.lock().unwrap().is_empty() {
            self.sh.wake();
        }
    }

    /// 0 queued, 1 full (wait with send_wait), 2 closed, 3 dropped (slow), 4 closed (slow)
    #[pyo3(signature = (data, text = true))]
    fn send(&self, data: &Bound<'_, PyAny>, text: bool) -> PyResult<u8> {
        let f = if let Ok(s) = data.cast::<PyString>() {
            frame(if text { 0x1 } else { 0x2 }, s.to_str()?.as_bytes())
        } else {
            frame(if text { 0x1 } else { 0x2 }, data.cast::<PyBytes>()?.as_bytes())
        };
        if !self.accepted() {
            return Err(pyo3::exceptions::PyRuntimeError::new_err("WebSocket: call accept() before sending"));
        }
        Ok(self.sh.offer(f))
    }

    #[pyo3(signature = (data, text, event_loop, fut, resolve))]
    fn send_wait(&self, data: &Bound<'_, PyAny>, text: bool, event_loop: Py<PyAny>, fut: Py<PyAny>, resolve: Py<PyAny>) -> PyResult<()> {
        let f = if let Ok(s) = data.cast::<PyString>() {
            frame(if text { 0x1 } else { 0x2 }, s.to_str()?.as_bytes())
        } else {
            frame(if text { 0x1 } else { 0x2 }, data.cast::<PyBytes>()?.as_bytes())
        };
        let tx = if self.sh.close_sent.load(Ordering::Acquire) { None } else { self.sh.sender() };
        RUNTIME.spawn(async move {
            let ok = match tx {
                Some(tx) => tx.send(f).await.is_ok(),
                None => false,
            };
            Python::attach(|py| {
                let _ = event_loop.bind(py).call_method1("call_soon_threadsafe", (resolve.bind(py), fut.bind(py), ok));
            });
        });
        Ok(())
    }

    fn subscribe(&self, topic: String) {
        let mut mine = self.sh.topics.lock().unwrap();
        if mine.contains(&topic) || self.sh.closed.load(Ordering::Acquire) {
            return;
        }
        mine.push(topic.clone());
        TOPICS.write().unwrap().entry(topic).or_default().push((self.sh.id, Arc::downgrade(&self.sh)));
    }

    fn unsubscribe(&self, topic: String) {
        let mut mine = self.sh.topics.lock().unwrap();
        mine.retain(|t| *t != topic);
        let mut t = TOPICS.write().unwrap();
        if let Some(v) = t.get_mut(&topic) {
            v.retain(|(id, _)| *id != self.sh.id);
            if v.is_empty() {
                t.remove(&topic);
            }
        }
    }

    /// publish to a topic from this connection, skipping itself unless include_self
    #[pyo3(signature = (topic, data, text = true, include_self = false))]
    fn publish(&self, py: Python<'_>, topic: &str, data: &Bound<'_, PyAny>, text: bool, include_self: bool) -> PyResult<usize> {
        let payload: Vec<u8> = if let Ok(s) = data.cast::<PyString>() {
            s.to_str()?.as_bytes().to_vec()
        } else {
            data.cast::<PyBytes>()?.as_bytes().to_vec()
        };
        let f = frame(if text { 0x1 } else { 0x2 }, &payload);
        let skip = if include_self { None } else { Some(self.sh.id) };
        let topic = topic.to_owned();
        Ok(py.detach(move || publish_async(topic, f, skip)))
    }

    fn accepted(&self) -> bool {
        self.sh.decision.lock().unwrap().is_none()
    }

    fn is_closed(&self) -> bool {
        self.sh.closed.load(Ordering::Acquire) || self.sh.close_sent.load(Ordering::Acquire)
    }

    fn dropped(&self) -> u64 {
        self.sh.dropped.load(Ordering::Relaxed)
    }

    fn id(&self) -> u64 {
        self.sh.id
    }
}
