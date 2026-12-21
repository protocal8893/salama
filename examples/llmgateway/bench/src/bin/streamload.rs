//! Opens many long streaming requests at once and measures them.
//!
//!   streamload --port 8700 --streams 1000 [--path /v1/chat/completions] [--key k1]
//!              [--tokens 1000] [--ramp 500] [--disconnect 0] [--disconnect-after 3]
//!              [--timeout 300] [--label name]
//!
//! Each stream: POST a chat request with stream=true, read the server-sent events until
//! `data: [DONE]` (or the end). Measures time to the first token (TTFT), the gaps between
//! tokens, and how many streams completed. --ramp: new connections a second.
//! --disconnect 0.3: 30% of streams hang up after --disconnect-after seconds (a disconnect storm).
//! Prints one JSON line.

use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use llm_bench::{arg, arg_str, Dechunk, Hist, Rng};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpStream;

#[derive(Default)]
struct Totals {
    ttft: Hist,
    gap: Hist,
    completed: u64,
    hung_up: u64,
    failed: u64,
    short: u64,
    tokens: u64,
    pings: u64,
    errors: std::collections::BTreeMap<String, u64>,
}

struct One {
    ttft: Option<u64>,
    gaps: Hist,
    tokens: u64,
    pings: u64,
    done: bool,
}

#[tokio::main]
async fn main() {
    let port: u16 = arg("--port", 8700);
    let host = arg_str("--host", "127.0.0.1");
    let streams: usize = arg("--streams", 100);
    let path = arg_str("--path", "/v1/chat/completions");
    let key = arg_str("--key", "");
    let tokens: u64 = arg("--tokens", 1000);
    let ramp: f64 = arg("--ramp", 500.0);
    let disconnect: f64 = arg("--disconnect", 0.0);
    let disconnect_after: f64 = arg("--disconnect-after", 3.0);
    let timeout: f64 = arg("--timeout", 300.0);
    let label = arg_str("--label", "");
    let prompt = arg_str("--prompt", "");

    let totals = Arc::new(Mutex::new(Totals::default()));
    let t0 = Instant::now();
    let mut tasks = Vec::with_capacity(streams);
    let mut rng = Rng(0x2545_F491_4F6C_DD1D);
    for i in 0..streams {
        // ramp: connection i starts at i / ramp seconds
        let at = t0 + Duration::from_secs_f64(i as f64 / ramp.max(1.0));
        tokio::time::sleep_until(at.into()).await;
        let hang_up = if rng.f() < disconnect { Some(Duration::from_secs_f64(disconnect_after * (0.5 + rng.f()))) } else { None };
        let content = if prompt.is_empty() { format!("question number {i}: explain streaming") } else { prompt.clone() };
        let body = format!(
            "{{\"model\":\"mock\",\"stream\":true,\"max_tokens\":{tokens},\"messages\":[{{\"role\":\"user\",\"content\":\"{content}\"}}]}}"
        );
        let req = format!(
            "POST {path} HTTP/1.1\r\nHost: {host}:{port}\r\nContent-Type: application/json\r\nAuthorization: Bearer {key}\r\nAccept: text/event-stream\r\nConnection: close\r\nContent-Length: {}\r\n\r\n{body}",
            body.len()
        );
        let totals = totals.clone();
        let host = host.clone();
        tasks.push(tokio::spawn(async move {
            let r = tokio::time::timeout(Duration::from_secs_f64(timeout), one(&host, port, req, hang_up)).await;
            let mut t = totals.lock().unwrap();
            match r {
                Err(_) => *t.errors.entry("timeout".into()).or_default() += 1,
                Ok(Err(e)) => {
                    t.failed += 1;
                    *t.errors.entry(e).or_default() += 1;
                }
                Ok(Ok(o)) => {
                    if let Some(us) = o.ttft {
                        t.ttft.add(us);
                    }
                    t.gap.merge(&o.gaps);
                    t.tokens += o.tokens;
                    t.pings += o.pings;
                    if hang_up.is_some() && !o.done {
                        t.hung_up += 1;
                    } else if o.done {
                        t.completed += 1;
                    } else {
                        t.short += 1;
                    }
                }
            }
        }));
    }
    for t in tasks {
        let _ = t.await;
    }
    let t = totals.lock().unwrap();
    let timeouts = t.errors.get("timeout").copied().unwrap_or(0);
    let errors: Vec<String> = t.errors.iter().map(|(k, v)| format!("\"{}\":{v}", k.replace('"', "'"))).collect();
    println!(
        "{{\"label\":\"{label}\",\"streams\":{streams},\"completed\":{},\"hung_up\":{},\"failed\":{},\"ended_early\":{},\"timeouts\":{timeouts},\"tokens\":{},\"pings\":{},\"ttft_p50_ms\":{:.1},\"ttft_p99_ms\":{:.1},\"ttft_max_ms\":{:.1},\"gap_p50_ms\":{:.1},\"gap_p99_ms\":{:.1},\"gap_p999_ms\":{:.1},\"gap_max_ms\":{:.1},\"elapsed_s\":{:.1},\"errors\":{{{}}}}}",
        t.completed,
        t.hung_up,
        t.failed,
        t.short,
        t.tokens,
        t.pings,
        t.ttft.q(0.5),
        t.ttft.q(0.99),
        t.ttft.max as f64 / 1000.0,
        t.gap.q(0.5),
        t.gap.q(0.99),
        t.gap.q(0.999),
        t.gap.max as f64 / 1000.0,
        t0.elapsed().as_secs_f64(),
        errors.join(",")
    );
}

async fn one(host: &str, port: u16, req: String, hang_up: Option<Duration>) -> Result<One, String> {
    let start = Instant::now();
    let mut s = TcpStream::connect((host, port)).await.map_err(|e| format!("connect: {}", e.kind()))?;
    let _ = s.set_nodelay(true);
    s.write_all(req.as_bytes()).await.map_err(|e| format!("send: {}", e.kind()))?;
    let mut buf = Vec::with_capacity(8192);
    let mut tmp = vec![0u8; 16384];
    // head
    let head_end = loop {
        if let Some(p) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
            break p + 4;
        }
        let n = s.read(&mut tmp).await.map_err(|e| format!("read: {}", e.kind()))?;
        if n == 0 {
            return Err("closed before answering".into());
        }
        buf.extend_from_slice(&tmp[..n]);
    };
    let head = String::from_utf8_lossy(&buf[..head_end]).to_ascii_lowercase();
    let status = head.split_whitespace().nth(1).unwrap_or("0").to_owned();
    if status != "200" {
        return Err(format!("status {status}"));
    }
    let chunked = head.contains("transfer-encoding: chunked");
    let mut dechunk = Dechunk::default();
    let mut body: Vec<u8> = Vec::new();
    let mut feed = buf[head_end..].to_vec();
    let mut o = One { ttft: None, gaps: Hist::default(), tokens: 0, pings: 0, done: false };
    let mut last: Option<Instant> = None;
    let deadline = hang_up.map(|d| start + d);
    loop {
        if chunked {
            dechunk.push(&feed, &mut body)?;
        } else {
            body.extend_from_slice(&feed);
        }
        feed.clear();
        // whole events
        while let Some(p) = body.windows(2).position(|w| w == b"\n\n") {
            let ev: Vec<u8> = body.drain(..p + 2).collect();
            let ev = String::from_utf8_lossy(&ev);
            let ev = ev.trim();
            if ev.starts_with(':') {
                o.pings += 1;
                continue;
            }
            if ev.contains("data: [DONE]") {
                o.done = true;
                continue;
            }
            if ev.contains("\"content\"") || ev.contains("\"delta\"") || ev.starts_with("data:") {
                let now = Instant::now();
                if !ev.contains("\"delta\":{}") {
                    o.tokens += 1;
                    match last {
                        None => o.ttft = Some((now - start).as_micros() as u64),
                        Some(l) => o.gaps.add((now - l).as_micros() as u64),
                    }
                    last = Some(now);
                }
            }
        }
        if o.done || (chunked && dechunk.done) {
            return Ok(o);
        }
        let n = match deadline {
            Some(d) => match tokio::time::timeout_at(d.into(), s.read(&mut tmp)).await {
                Ok(r) => r,
                Err(_) => return Ok(o), // hang up mid-stream
            },
            None => s.read(&mut tmp).await,
        }
        .map_err(|e| format!("read: {}", e.kind()))?;
        if n == 0 {
            return Ok(o);
        }
        feed.extend_from_slice(&tmp[..n]);
    }
}
