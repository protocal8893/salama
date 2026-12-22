//! iotload: simulated IoT devices and dashboard viewers for examples/iot.
//!
//!   iotload --port 8750 --devices 5000 --rate 1 --viewers 1000 --duration 30
//!
//! Devices connect to /ws/device (or POST /api/ingest with --mode http) and send readings at
//! --rate messages per second each (--batch readings per message). A reading is a temperature
//! spike with probability --spike; the server answers each spike with an alert to every viewer,
//! and viewers measure the time from the device's send to their receipt ("fan-out latency").
//! Viewers connect to /ws/dashboard and count summaries and alerts. --slow-viewers connect and
//! never read. --storm-at S drops --storm-frac of all connections at once (no close frame, like a
//! network failure) and reconnects them at once.
//!
//! Connections come from --sources loopback addresses (127.0.0.1, 127.0.0.2, ...), so that more
//! than ~16,000 of them fit in Windows' ephemeral port range.
//!
//! Prints one JSON line of results. Its own WebSocket client: no dependency besides tokio.

use std::net::{Ipv4Addr, SocketAddr, SocketAddrV4};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering::Relaxed};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpSocket, TcpStream};

// ------------------------------------------------------------------ helpers

fn arg<T: std::str::FromStr>(name: &str, default: T) -> T {
    let v: Vec<String> = std::env::args().collect();
    v.iter()
        .position(|a| a == name)
        .and_then(|i| v.get(i + 1))
        .map(|x| x.parse().unwrap_or_else(|_| panic!("bad value for {name}")))
        .unwrap_or(default)
}

struct Rng(u64);
impl Rng {
    fn next(&mut self) -> u64 {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        self.0
    }
    fn f(&mut self) -> f64 {
        (self.next() >> 11) as f64 / (1u64 << 53) as f64
    }
}

#[derive(Clone)]
struct Hist {
    counts: Vec<u64>,
    n: u64,
    max: u64,
}
impl Hist {
    fn new() -> Self {
        Hist { counts: vec![0; 600], n: 0, max: 0 }
    }
    fn bucket(us: u64) -> usize {
        if us < 100 { us as usize } else { (100.0 + ((us as f64 / 100.0).ln() / 1.04f64.ln())) as usize }.min(599)
    }
    fn value(b: usize) -> u64 {
        if b < 100 { b as u64 } else { (100.0 * 1.04f64.powf((b - 100) as f64 + 0.5)) as u64 }
    }
    fn add(&mut self, us: u64) {
        self.counts[Self::bucket(us)] += 1;
        self.n += 1;
        self.max = self.max.max(us);
    }
    fn merge(&mut self, o: &Hist) {
        for (a, b) in self.counts.iter_mut().zip(&o.counts) {
            *a += b;
        }
        self.n += o.n;
        self.max = self.max.max(o.max);
    }
    /// milliseconds at quantile q
    fn q(&self, q: f64) -> f64 {
        if self.n == 0 {
            return 0.0;
        }
        let target = ((self.n as f64) * q).ceil().max(1.0) as u64;
        let mut seen = 0;
        for (b, c) in self.counts.iter().enumerate() {
            seen += c;
            if seen >= target {
                return Self::value(b).min(self.max) as f64 / 1000.0;
            }
        }
        self.max as f64 / 1000.0
    }
}

fn now_ms() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs_f64() * 1000.0
}

// ------------------------------------------------------------------ the WebSocket client

struct Cfg {
    port: u16,
    sources: u8,
}

async fn tcp(cfg: &Cfg, i: usize) -> std::io::Result<TcpStream> {
    let src = Ipv4Addr::new(127, 0, 0, 1 + (i % cfg.sources as usize) as u8);
    let sock = TcpSocket::new_v4()?;
    sock.bind(SocketAddr::V4(SocketAddrV4::new(src, 0)))?;
    let s = sock.connect(SocketAddr::V4(SocketAddrV4::new(Ipv4Addr::LOCALHOST, cfg.port))).await?;
    s.set_nodelay(true)?;
    Ok(s)
}

async fn ws_connect(cfg: &Cfg, i: usize, path: &str) -> std::io::Result<(TcpStream, Vec<u8>)> {
    let mut s = tcp(cfg, i).await?;
    let req = format!(
        "GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\
         Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n",
        cfg.port
    );
    s.write_all(req.as_bytes()).await?;
    let mut buf = Vec::with_capacity(1024);
    let mut tmp = [0u8; 2048];
    loop {
        let n = s.read(&mut tmp).await?;
        if n == 0 {
            return Err(std::io::Error::other("closed during handshake"));
        }
        buf.extend_from_slice(&tmp[..n]);
        if let Some(end) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
            if !buf.starts_with(b"HTTP/1.1 101") {
                let line = String::from_utf8_lossy(&buf[..buf.iter().position(|&b| b == b'\r').unwrap_or(20)]).into_owned();
                return Err(std::io::Error::other(line));
            }
            return Ok((s, buf[end + 4..].to_vec()));
        }
    }
}

fn client_frame(op: u8, payload: &[u8], rng: &mut Rng) -> Vec<u8> {
    let mut f = Vec::with_capacity(payload.len() + 14);
    f.push(0x80 | op);
    let n = payload.len();
    if n < 126 {
        f.push(0x80 | n as u8);
    } else if n < 65536 {
        f.push(0x80 | 126);
        f.extend_from_slice(&(n as u16).to_be_bytes());
    } else {
        f.push(0x80 | 127);
        f.extend_from_slice(&(n as u64).to_be_bytes());
    }
    let m = (rng.next() as u32).to_be_bytes();
    f.extend_from_slice(&m);
    f.extend(payload.iter().enumerate().map(|(i, b)| b ^ m[i & 3]));
    f
}

/// Parses whole server frames out of `buf`: (opcode, payload range). Returns bytes consumed.
fn parse_frames(buf: &[u8], out: &mut Vec<(u8, usize, usize)>) -> usize {
    let mut at = 0;
    loop {
        if buf.len() < at + 2 {
            return at;
        }
        let op = buf[at] & 0x0f;
        let mut len = (buf[at + 1] & 0x7f) as usize;
        let mut h = 2;
        if len == 126 {
            if buf.len() < at + 4 {
                return at;
            }
            len = u16::from_be_bytes([buf[at + 2], buf[at + 3]]) as usize;
            h = 4;
        } else if len == 127 {
            if buf.len() < at + 10 {
                return at;
            }
            len = u64::from_be_bytes(buf[at + 2..at + 10].try_into().unwrap()) as usize;
            h = 10;
        }
        if buf.len() < at + h + len {
            return at;
        }
        out.push((op, at + h, at + h + len));
        at += h + len;
    }
}

/// `"t":<number>` in an alert message
fn alert_t(msg: &[u8]) -> Option<f64> {
    let i = msg.windows(4).position(|w| w == b"\"t\":")? + 4;
    let end = msg[i..].iter().position(|&b| b == b',' || b == b'}')? + i;
    std::str::from_utf8(&msg[i..end]).ok()?.parse().ok()
}

// ------------------------------------------------------------------ shared counters

#[derive(Default)]
struct Stats {
    dev_connected: AtomicU64,
    dev_failed: AtomicU64,
    dev_lost: AtomicU64,
    msgs: AtomicU64,
    readings: AtomicU64,
    steady_readings: AtomicU64,
    spikes: AtomicU64,
    http_errors: AtomicU64,
    view_connected: AtomicU64,
    view_failed: AtomicU64,
    view_lost: AtomicU64,
    summaries: AtomicU64,
    alerts: AtomicU64,
    alerts_steady: AtomicU64,
    reconnects: AtomicU64,
    retries: AtomicU64,
    reconnect_failed: AtomicU64,
}

struct Shared {
    cfg: Cfg,
    st: Stats,
    stop: AtomicBool,
    /// viewers keep reading a little longer, for the alerts still on their way
    view_stop: AtomicBool,
    start: Instant,
    /// wall clock (ms) of the steady phase: spikes sent in it should reach every viewer
    steady_ms: Mutex<(f64, f64)>,
    steady_from: f64,
    storm_at: f64,
    storm_frac: f64,
    lat: Mutex<Hist>,
    recon: Mutex<Hist>,
    connect: Mutex<Hist>,
    errors: Mutex<std::collections::BTreeMap<String, u64>>,
}

impl Shared {
    /// Connects like a real device or browser would: on failure, retries after 0.5, 1, 2, 4 s.
    async fn connect(&self, i: usize, path: &str) -> Option<(TcpStream, Vec<u8>)> {
        let mut wait = Duration::from_millis(500);
        for attempt in 0..5 {
            match ws_connect(&self.cfg, i, path).await {
                Ok(x) => return Some(x),
                Err(e) => {
                    self.err(&e);
                    if attempt == 4 || self.stop.load(Relaxed) {
                        return None;
                    }
                    self.st.retries.fetch_add(1, Relaxed);
                    tokio::time::sleep(wait).await;
                    wait *= 2;
                }
            }
        }
        None
    }

    fn err(&self, e: &std::io::Error) {
        let k = e.to_string();
        let k = if k.len() > 80 { k[..80].to_owned() } else { k };
        *self.errors.lock().unwrap().entry(k).or_default() += 1;
    }
    fn t(&self) -> f64 {
        self.start.elapsed().as_secs_f64()
    }
    /// does connection `i` take part in the storm?
    fn in_storm(&self, i: usize) -> bool {
        self.storm_at > 0.0 && ((i as u64).wrapping_mul(2654435761) % 1000) < (self.storm_frac * 1000.0) as u64
    }
}

// ------------------------------------------------------------------ devices

async fn device(sh: Arc<Shared>, i: usize, rate: f64, batch: usize, spike: f64, sites: usize, delay: Duration) {
    tokio::time::sleep(delay).await;
    let mut rng = Rng(0x9E3779B97F4A7C15 ^ ((i as u64 + 1) * 0x2545F4914F6CDD1D));
    let name = format!("dev-{i}");
    let site = i % sites;
    let mut stormed = !sh.in_storm(i);
    let t0 = Instant::now();
    let (mut s, _) = match sh.connect(i, "/ws/device").await {
        Some(x) => x,
        None => {
            sh.st.dev_failed.fetch_add(1, Relaxed);
            return;
        }
    };
    sh.connect.lock().unwrap().add(t0.elapsed().as_micros() as u64);
    sh.st.dev_connected.fetch_add(1, Relaxed);
    let period = Duration::from_secs_f64(1.0 / rate);
    // start at a random point of the period, so devices don't all send at once
    let mut next = tokio::time::Instant::now() + period.mul_f64(rng.f());
    let mut last_spike = false;
    let mut rbuf = vec![0u8; 4096];
    let mut text = String::with_capacity(96 * batch);
    while !sh.stop.load(Relaxed) {
        tokio::select! {
            _ = tokio::time::sleep_until(next) => {}
            r = s.read(&mut rbuf) => {
                // pings, error replies: only notice a lost connection
                if matches!(r, Ok(0) | Err(_)) {
                    sh.st.dev_lost.fetch_add(1, Relaxed);
                    return;
                }
                continue;
            }
        }
        next += period;
        if !stormed && sh.t() >= sh.storm_at {
            stormed = true;
            drop(s); // abrupt: no close frame
            let t1 = Instant::now();
            match sh.connect(i, "/ws/device").await {
                Some((s2, _)) => {
                    s = s2;
                    sh.recon.lock().unwrap().add(t1.elapsed().as_micros() as u64);
                    sh.st.reconnects.fetch_add(1, Relaxed);
                }
                None => {
                    sh.st.reconnect_failed.fetch_add(1, Relaxed);
                    return;
                }
            }
            next = tokio::time::Instant::now() + period;
            continue;
        }
        text.clear();
        if batch > 1 {
            text.push('[');
        }
        let mut spikes = 0;
        for k in 0..batch {
            let is_spike = !last_spike && rng.f() < spike;
            last_spike = is_spike;
            spikes += is_spike as u64;
            let temp = if is_spike { 75.0 + rng.f() * 10.0 } else { 20.0 + (site as f64) + rng.f() * 4.0 };
            if k > 0 {
                text.push(',');
            }
            text.push_str(&format!(
                "{{\"d\":\"{name}\",\"s\":{site},\"t\":{:.3},\"temp\":{temp:.2},\"hum\":{:.1}}}",
                now_ms(),
                40.0 + rng.f() * 20.0
            ));
        }
        if batch > 1 {
            text.push(']');
        }
        let f = client_frame(1, text.as_bytes(), &mut rng);
        if s.write_all(&f).await.is_err() {
            sh.st.dev_lost.fetch_add(1, Relaxed);
            return;
        }
        sh.st.msgs.fetch_add(1, Relaxed);
        sh.st.readings.fetch_add(batch as u64, Relaxed);
        sh.st.spikes.fetch_add(spikes, Relaxed);
        if sh.t() >= sh.steady_from {
            sh.st.steady_readings.fetch_add(batch as u64, Relaxed);
        }
    }
    let _ = s.write_all(&client_frame(8, &1000u16.to_be_bytes(), &mut rng)).await;
}

/// --mode http: connection i POSTs batches of `batch` readings (from virtual devices) `rate` times a second
async fn http_poster(sh: Arc<Shared>, i: usize, rate: f64, batch: usize, spike: f64, sites: usize, delay: Duration) {
    tokio::time::sleep(delay).await;
    let mut rng = Rng(0xA0761D6478BD642F ^ ((i as u64 + 1) * 0x2545F4914F6CDD1D));
    let mut s = match tcp(&sh.cfg, i).await {
        Ok(s) => s,
        Err(e) => {
            sh.st.dev_failed.fetch_add(1, Relaxed);
            sh.err(&e);
            return;
        }
    };
    sh.st.dev_connected.fetch_add(1, Relaxed);
    let period = Duration::from_secs_f64(1.0 / rate);
    let mut next = tokio::time::Instant::now() + period.mul_f64(rng.f());
    let mut rbuf = vec![0u8; 8192];
    let mut last_spike = vec![false; batch];
    while !sh.stop.load(Relaxed) {
        tokio::time::sleep_until(next).await;
        next += period;
        let mut body = String::with_capacity(96 * batch + 2);
        body.push('[');
        let mut spikes = 0;
        for k in 0..batch {
            let is_spike = !last_spike[k] && rng.f() < spike;
            last_spike[k] = is_spike;
            spikes += is_spike as u64;
            let site = (i * batch + k) % sites;
            let temp = if is_spike { 75.0 + rng.f() * 10.0 } else { 20.0 + site as f64 + rng.f() * 4.0 };
            if k > 0 {
                body.push(',');
            }
            body.push_str(&format!(
                "{{\"d\":\"h{i}-{k}\",\"s\":{site},\"t\":{:.3},\"temp\":{temp:.2},\"hum\":{:.1}}}",
                now_ms(),
                40.0 + rng.f() * 20.0
            ));
        }
        body.push(']');
        let req = format!(
            "POST /api/ingest HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}",
            body.len()
        );
        if s.write_all(req.as_bytes()).await.is_err() {
            sh.st.dev_lost.fetch_add(1, Relaxed);
            return;
        }
        // read the (small, Content-Length) response
        let mut got = Vec::new();
        loop {
            match s.read(&mut rbuf).await {
                Ok(0) | Err(_) => {
                    sh.st.dev_lost.fetch_add(1, Relaxed);
                    return;
                }
                Ok(n) => got.extend_from_slice(&rbuf[..n]),
            }
            if let Some(end) = got.windows(4).position(|w| w == b"\r\n\r\n") {
                let head = String::from_utf8_lossy(&got[..end]).to_ascii_lowercase();
                let cl: usize = head
                    .lines()
                    .find_map(|l| l.strip_prefix("content-length:").map(|v| v.trim().parse().unwrap_or(0)))
                    .unwrap_or(0);
                if got.len() >= end + 4 + cl {
                    if !head.starts_with("http/1.1 200") {
                        sh.st.http_errors.fetch_add(1, Relaxed);
                    }
                    break;
                }
            }
        }
        sh.st.msgs.fetch_add(1, Relaxed);
        sh.st.readings.fetch_add(batch as u64, Relaxed);
        sh.st.spikes.fetch_add(spikes, Relaxed);
        if sh.t() >= sh.steady_from {
            sh.st.steady_readings.fetch_add(batch as u64, Relaxed);
        }
    }
}

// ------------------------------------------------------------------ viewers

async fn viewer(sh: Arc<Shared>, i: usize, slow: bool, delay: Duration) {
    tokio::time::sleep(delay).await;
    let mut rng = Rng(0xE7037ED1A0B428DB ^ ((i as u64 + 1) * 0x9E3779B97F4A7C15));
    let t0 = Instant::now();
    let (mut s, mut buf) = match sh.connect(1_000_000 + i, "/ws/dashboard").await {
        Some(x) => x,
        None => {
            sh.st.view_failed.fetch_add(1, Relaxed);
            return;
        }
    };
    sh.connect.lock().unwrap().add(t0.elapsed().as_micros() as u64);
    sh.st.view_connected.fetch_add(1, Relaxed);
    if slow {
        // never reads: the server's queue for it fills up
        while !sh.view_stop.load(Relaxed) {
            tokio::time::sleep(Duration::from_millis(200)).await;
        }
        return;
    }
    let mut stormed = !sh.in_storm(1_000_000 + i);
    let mut lat = Hist::new();
    let mut frames = Vec::new();
    let mut tmp = vec![0u8; 64 * 1024];
    let (mut summaries, mut alerts, mut steady) = (0u64, 0u64, 0u64);
    loop {
        if sh.view_stop.load(Relaxed) {
            break;
        }
        if !stormed && sh.t() >= sh.storm_at {
            stormed = true;
            drop(s);
            let t1 = Instant::now();
            match sh.connect(1_000_000 + i, "/ws/dashboard").await {
                Some((s2, b2)) => {
                    s = s2;
                    buf = b2;
                    sh.recon.lock().unwrap().add(t1.elapsed().as_micros() as u64);
                    sh.st.reconnects.fetch_add(1, Relaxed);
                }
                None => {
                    sh.st.reconnect_failed.fetch_add(1, Relaxed);
                    break;
                }
            }
        }
        let r = tokio::time::timeout(Duration::from_millis(200), s.read(&mut tmp)).await;
        let n = match r {
            Err(_) => continue, // check stop / storm
            Ok(Ok(0)) | Ok(Err(_)) => {
                sh.st.view_lost.fetch_add(1, Relaxed);
                break;
            }
            Ok(Ok(n)) => n,
        };
        buf.extend_from_slice(&tmp[..n]);
        frames.clear();
        let used = parse_frames(&buf, &mut frames);
        let now = now_ms();
        let mut pong = None;
        for &(op, a, b) in &frames {
            let m = &buf[a..b];
            match op {
                1 => {
                    if m.starts_with(b"{\"type\":\"summary\"") {
                        summaries += 1;
                    } else if m.starts_with(b"{\"type\":\"alert\"") {
                        alerts += 1;
                        if let Some(t) = alert_t(m) {
                            lat.add(((now - t).max(0.0) * 1000.0) as u64);
                            let (a, b) = *sh.steady_ms.lock().unwrap();
                            if t >= a && t < b {
                                steady += 1;
                            }
                        }
                    }
                }
                9 => pong = Some(m.to_vec()),
                8 => {
                    sh.st.view_lost.fetch_add(1, Relaxed);
                    sh.st.summaries.fetch_add(summaries, Relaxed);
                    sh.st.alerts.fetch_add(alerts, Relaxed);
                    sh.st.alerts_steady.fetch_add(steady, Relaxed);
                    sh.lat.lock().unwrap().merge(&lat);
                    return;
                }
                _ => {}
            }
        }
        buf.drain(..used);
        if let Some(p) = pong {
            let _ = s.write_all(&client_frame(10, &p, &mut rng)).await;
        }
    }
    sh.st.summaries.fetch_add(summaries, Relaxed);
    sh.st.alerts.fetch_add(alerts, Relaxed);
    sh.st.alerts_steady.fetch_add(steady, Relaxed);
    sh.lat.lock().unwrap().merge(&lat);
}

// ------------------------------------------------------------------ main

fn main() {
    let threads: usize = arg("--threads", 0);
    let mut rt = tokio::runtime::Builder::new_multi_thread();
    rt.enable_all();
    if threads > 0 {
        rt.worker_threads(threads);
    }
    rt.build().unwrap().block_on(run());
}

async fn run() {
    let port: u16 = arg("--port", 8750);
    let devices: usize = arg("--devices", 1000);
    let rate: f64 = arg("--rate", 1.0);
    let batch: usize = arg("--batch", 1);
    let mode: String = arg("--mode", "ws".to_owned());
    let viewers: usize = arg("--viewers", 0);
    let slow_viewers: usize = arg("--slow-viewers", 0);
    let duration: f64 = arg("--duration", 20.0);
    let ramp: f64 = arg("--ramp", 5.0);
    let spike: f64 = arg("--spike", 0.002);
    let sites: usize = arg("--sites", 8);
    let sources: u8 = arg("--sources", 4);
    let storm_at: f64 = arg("--storm-at", 0.0);
    let storm_frac: f64 = arg("--storm-frac", 0.5);
    let label: String = arg("--label", String::new());

    let sh = Arc::new(Shared {
        cfg: Cfg { port, sources: sources.max(1) },
        st: Stats::default(),
        stop: AtomicBool::new(false),
        view_stop: AtomicBool::new(false),
        start: Instant::now(),
        steady_ms: Mutex::new((f64::MAX, f64::MAX)),
        steady_from: ramp + 2.0,
        storm_at,
        storm_frac,
        lat: Mutex::new(Hist::new()),
        recon: Mutex::new(Hist::new()),
        connect: Mutex::new(Hist::new()),
        errors: Mutex::new(Default::default()),
    });
    let mut tasks = Vec::new();
    // viewers first (spread over the first half of the ramp), then devices over the whole ramp
    let all_viewers = viewers + slow_viewers;
    for i in 0..all_viewers {
        let d = Duration::from_secs_f64(ramp * 0.5 * i as f64 / all_viewers.max(1) as f64);
        tasks.push(tokio::spawn(viewer(sh.clone(), i, i >= viewers, d)));
    }
    for i in 0..devices {
        let d = Duration::from_secs_f64(ramp * i as f64 / devices.max(1) as f64);
        if mode == "http" {
            tasks.push(tokio::spawn(http_poster(sh.clone(), i, rate, batch, spike, sites, d)));
        } else {
            tasks.push(tokio::spawn(device(sh.clone(), i, rate, batch, spike, sites, d)));
        }
    }
    tokio::time::sleep(Duration::from_secs_f64(sh.steady_from)).await;
    let spikes0 = sh.st.spikes.load(Relaxed);
    let readings0 = sh.st.readings.load(Relaxed);
    let steady0 = Instant::now();
    sh.steady_ms.lock().unwrap().0 = now_ms();
    tokio::time::sleep(Duration::from_secs_f64((duration - sh.steady_from).max(1.0))).await;
    sh.steady_ms.lock().unwrap().1 = now_ms();
    let spikes_steady = sh.st.spikes.load(Relaxed) - spikes0;
    let readings_steady = sh.st.readings.load(Relaxed) - readings0;
    let steady_secs = steady0.elapsed().as_secs_f64();
    sh.stop.store(true, Relaxed);
    tokio::time::sleep(Duration::from_millis(1500)).await;
    sh.view_stop.store(true, Relaxed);
    // let the alerts still in flight arrive
    for t in tasks {
        let _ = tokio::time::timeout(Duration::from_secs(10), t).await;
    }
    let st = &sh.st;
    let lat = sh.lat.lock().unwrap().clone();
    let recon = sh.recon.lock().unwrap().clone();
    let conn = sh.connect.lock().unwrap().clone();
    let spikes = st.spikes.load(Relaxed);
    let alerts = st.alerts.load(Relaxed);
    let live_viewers = st.view_connected.load(Relaxed).saturating_sub(slow_viewers as u64);
    // a storm drops connections: delivery is then only meaningful as "received", not a ratio
    let expected = spikes_steady * live_viewers;
    let errors: Vec<String> =
        sh.errors.lock().unwrap().iter().map(|(k, v)| format!("{:?}: {v}", k.replace('"', "'"))).collect();
    println!(
        "{{\"label\":\"{label}\",\"mode\":\"{mode}\",\"devices\":{devices},\"rate\":{rate},\"batch\":{batch},\
\"viewers\":{viewers},\"slow_viewers\":{slow_viewers},\"duration\":{duration},\
\"devices_connected\":{},\"devices_failed\":{},\"devices_lost\":{},\"messages\":{},\"readings\":{},\
\"readings_per_s\":{:.0},\"http_errors\":{},\
\"viewers_connected\":{},\"viewers_failed\":{},\"viewers_lost\":{},\"summaries\":{},\
\"summaries_per_viewer_s\":{:.2},\"spikes\":{spikes},\"spikes_steady\":{spikes_steady},\"alerts_received\":{alerts},\
\"alert_delivery\":{:.4},\"latency_ms\":{{\"p50\":{:.1},\"p90\":{:.1},\"p99\":{:.1},\"max\":{:.1},\"n\":{}}},\
\"connect_ms\":{{\"p50\":{:.1},\"p99\":{:.1},\"max\":{:.1}}},\"connect_retries\":{},\
\"storm\":{{\"at\":{storm_at},\"reconnected\":{},\"failed\":{},\"p50_ms\":{:.1},\"p99_ms\":{:.1},\"max_ms\":{:.1}}},\
\"errors\":{{{}}}}}",
        st.dev_connected.load(Relaxed),
        st.dev_failed.load(Relaxed),
        st.dev_lost.load(Relaxed),
        st.msgs.load(Relaxed),
        st.readings.load(Relaxed),
        readings_steady as f64 / steady_secs,
        st.http_errors.load(Relaxed),
        st.view_connected.load(Relaxed),
        st.view_failed.load(Relaxed),
        st.view_lost.load(Relaxed),
        st.summaries.load(Relaxed),
        st.summaries.load(Relaxed) as f64 / live_viewers.max(1) as f64 / duration,
        if expected > 0 { st.alerts_steady.load(Relaxed) as f64 / expected as f64 } else { 0.0 },
        lat.q(0.5),
        lat.q(0.9),
        lat.q(0.99),
        lat.max as f64 / 1000.0,
        lat.n,
        conn.q(0.5),
        conn.q(0.99),
        conn.max as f64 / 1000.0,
        st.retries.load(Relaxed),
        st.reconnects.load(Relaxed),
        st.reconnect_failed.load(Relaxed),
        recon.q(0.5),
        recon.q(0.99),
        recon.max as f64 / 1000.0,
        errors.join(",")
    );
}
