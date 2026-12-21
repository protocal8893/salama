//! A pretend LLM API (OpenAI-style /v1/chat/completions), for testing gateways for free.
//!
//!   mockllm --port 9100 [--ttft-ms 300] [--tps 30] [--tokens 1000] [--jitter 0.2]
//!           [--error-rate 0] [--stall-rate 0] [--stall-ms 60000]
//!
//! stream=true answers with server-sent events, one token at a time, at --tps tokens a second
//! after --ttft-ms; "max_tokens" in the request sets the answer length. --error-rate: share of
//! requests answered 500 at once; --stall-rate: share of streams that stop sending halfway (and
//! keep the connection open for --stall-ms). GET /stats: streams started / completed / cancelled
//! by the client (cancelled is how a gateway shows it stops the upstream when its client leaves).
//! For tests: a prompt containing FAIL_PLEASE is answered 500, STALL_PLEASE stalls halfway.

use std::sync::atomic::{AtomicU64, Ordering::Relaxed};
use std::sync::Arc;
use std::time::Duration;

use llm_bench::{arg, Rng};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

#[derive(Clone, Copy)]
struct Cfg {
    ttft: Duration,
    tps: f64,
    tokens: u64,
    jitter: f64,
    error_rate: f64,
    stall_rate: f64,
    stall: Duration,
}

#[derive(Default)]
struct Stats {
    requests: AtomicU64,
    started: AtomicU64,
    completed: AtomicU64,
    cancelled: AtomicU64,
    errors: AtomicU64,
    stalled: AtomicU64,
    active: AtomicU64,
    tokens: AtomicU64,
}

const WORDS: &[&str] = &[
    "The", " answer", " depends", " on", " the", " question", ",", " but", " here", " is", " a", " careful", " reply", " with",
    " several", " parts", ".", " First", ",", " consider", " the", " context", " and", " the", " data", ";", " then", " check",
    " each", " step", " again", ".",
];

#[tokio::main]
async fn main() {
    let port: u16 = arg("--port", 9100);
    let cfg = Cfg {
        ttft: Duration::from_millis(arg("--ttft-ms", 300)),
        tps: arg("--tps", 30.0),
        tokens: arg("--tokens", 1000),
        jitter: arg("--jitter", 0.2),
        error_rate: arg("--error-rate", 0.0),
        stall_rate: arg("--stall-rate", 0.0),
        stall: Duration::from_millis(arg("--stall-ms", 60000)),
    };
    let stats = Arc::new(Stats::default());
    let l = TcpListener::bind(("127.0.0.1", port)).await.expect("bind");
    eprintln!("mockllm on http://127.0.0.1:{port} ({} tokens at {} tok/s after {:?})", cfg.tokens, cfg.tps, cfg.ttft);
    let seed = AtomicU64::new(0x9E37_79B9_7F4A_7C15);
    loop {
        let Ok((s, _)) = l.accept().await else { continue };
        let _ = s.set_nodelay(true);
        let stats = stats.clone();
        let rng = Rng(seed.fetch_add(0x9E37_79B9_7F4A_7C15, Relaxed) | 1);
        tokio::spawn(async move {
            let _ = conn(s, cfg, stats, rng).await;
        });
    }
}

async fn conn(mut s: TcpStream, cfg: Cfg, stats: Arc<Stats>, mut rng: Rng) -> std::io::Result<()> {
    let mut buf = Vec::with_capacity(4096);
    let mut tmp = [0u8; 8192];
    loop {
        // one request (keep-alive unless the client says close)
        buf.clear();
        let head_end = loop {
            if let Some(p) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
                break p + 4;
            }
            let n = s.read(&mut tmp).await?;
            if n == 0 {
                return Ok(());
            }
            buf.extend_from_slice(&tmp[..n]);
        };
        let head = String::from_utf8_lossy(&buf[..head_end]).to_ascii_lowercase();
        let len: usize = head
            .split("\r\ncontent-length:")
            .nth(1)
            .and_then(|r| r.split("\r\n").next())
            .and_then(|v| v.trim().parse().ok())
            .unwrap_or(0);
        while buf.len() < head_end + len {
            let n = s.read(&mut tmp).await?;
            if n == 0 {
                return Ok(());
            }
            buf.extend_from_slice(&tmp[..n]);
        }
        let body = String::from_utf8_lossy(&buf[head_end..head_end + len]).into_owned();
        let close = head.contains("\r\nconnection: close");
        let path = head.split_whitespace().nth(1).unwrap_or("/").to_owned();
        if head.starts_with("get") {
            let out = if path == "/stats" {
                format!(
                    "{{\"requests\":{},\"started\":{},\"completed\":{},\"cancelled\":{},\"errors\":{},\"stalled\":{},\"active\":{},\"tokens\":{}}}",
                    stats.requests.load(Relaxed),
                    stats.started.load(Relaxed),
                    stats.completed.load(Relaxed),
                    stats.cancelled.load(Relaxed),
                    stats.errors.load(Relaxed),
                    stats.stalled.load(Relaxed),
                    stats.active.load(Relaxed),
                    stats.tokens.load(Relaxed)
                )
            } else if path == "/stats/reset" {
                for c in [&stats.requests, &stats.started, &stats.completed, &stats.cancelled, &stats.errors, &stats.stalled, &stats.tokens] {
                    c.store(0, Relaxed);
                }
                "{\"ok\":true}".into()
            } else {
                "{\"ok\":true}".into()
            };
            s.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{out}", out.len()).as_bytes())
                .await?;
            if close {
                return Ok(());
            }
            continue;
        }
        stats.requests.fetch_add(1, Relaxed);
        if rng.f() < cfg.error_rate || body.contains("FAIL_PLEASE") {
            stats.errors.fetch_add(1, Relaxed);
            let msg = "{\"error\":{\"message\":\"mock overloaded\",\"type\":\"server_error\"}}";
            s.write_all(format!("HTTP/1.1 500 Internal Server Error\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{msg}", msg.len()).as_bytes()).await?;
            return Ok(());
        }
        let tokens = body
            .split("\"max_tokens\"")
            .nth(1)
            .and_then(|r| r.trim_start_matches([' ', ':']).split(|c: char| !c.is_ascii_digit()).next())
            .and_then(|v| v.parse().ok())
            .unwrap_or(cfg.tokens)
            .max(1);
        let stream = body.replace(' ', "").contains("\"stream\":true");
        tokio::time::sleep(cfg.ttft.mul_f64(1.0 + cfg.jitter * (rng.f() * 2.0 - 1.0))).await;
        if !stream {
            let text: String = (0..tokens).map(|i| WORDS[(i % WORDS.len() as u64) as usize]).collect();
            let out = format!(
                "{{\"id\":\"chatcmpl-mock\",\"object\":\"chat.completion\",\"model\":\"mock\",\"choices\":[{{\"index\":0,\"message\":{{\"role\":\"assistant\",\"content\":\"{text}\"}},\"finish_reason\":\"stop\"}}],\"usage\":{{\"prompt_tokens\":{},\"completion_tokens\":{tokens},\"total_tokens\":{}}}}}",
                body.len() / 4,
                body.len() / 4 + tokens as usize
            );
            s.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{out}", out.len()).as_bytes()).await?;
            stats.completed.fetch_add(1, Relaxed);
            if close {
                return Ok(());
            }
            continue;
        }
        stats.started.fetch_add(1, Relaxed);
        stats.active.fetch_add(1, Relaxed);
        let force_stall = body.contains("STALL_PLEASE");
        let r = sse(&mut s, cfg, &stats, &mut rng, tokens, force_stall).await;
        stats.active.fetch_sub(1, Relaxed);
        match r {
            Ok(()) => {
                stats.completed.fetch_add(1, Relaxed);
            }
            // a stall (counted as stalled) ends with TimedOut; anything else is the client leaving
            Err(e) => {
                if e.kind() != std::io::ErrorKind::TimedOut {
                    stats.cancelled.fetch_add(1, Relaxed);
                }
                return Ok(());
            }
        }
        if close {
            return Ok(());
        }
    }
}

async fn chunk(s: &mut TcpStream, data: &str) -> std::io::Result<()> {
    s.write_all(format!("{:x}\r\n{data}\r\n", data.len()).as_bytes()).await
}

async fn sse(s: &mut TcpStream, cfg: Cfg, stats: &Stats, rng: &mut Rng, tokens: u64, force_stall: bool) -> std::io::Result<()> {
    s.write_all(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\nTransfer-Encoding: chunked\r\n\r\n")
        .await?;
    let stall_at = if force_stall || rng.f() < cfg.stall_rate { Some(tokens / 2) } else { None };
    let gap = Duration::from_secs_f64(1.0 / cfg.tps.max(0.001));
    let start = tokio::time::Instant::now();
    for i in 0..tokens {
        if stall_at == Some(i) {
            stats.stalled.fetch_add(1, Relaxed);
            tokio::time::sleep(cfg.stall).await;
            return Err(std::io::ErrorKind::TimedOut.into());
        }
        let w = WORDS[(i % WORDS.len() as u64) as usize];
        let ev = format!(
            "data: {{\"id\":\"chatcmpl-mock\",\"object\":\"chat.completion.chunk\",\"model\":\"mock\",\"choices\":[{{\"index\":0,\"delta\":{{\"content\":\"{w}\"}},\"finish_reason\":null}}]}}\n\n"
        );
        chunk(s, &ev).await?;
        stats.tokens.fetch_add(1, Relaxed);
        // on schedule (no drift), with jitter
        let next = start + gap.mul_f64(i as f64 + 1.0 + cfg.jitter * (rng.f() - 0.5));
        tokio::time::sleep_until(next).await;
    }
    let last = format!(
        "data: {{\"id\":\"chatcmpl-mock\",\"object\":\"chat.completion.chunk\",\"model\":\"mock\",\"choices\":[{{\"index\":0,\"delta\":{{}},\"finish_reason\":\"stop\"}}],\"usage\":{{\"completion_tokens\":{tokens}}}}}\n\ndata: [DONE]\n\n"
    );
    chunk(s, &last).await?;
    s.write_all(b"0\r\n\r\n").await?;
    Ok(())
}
