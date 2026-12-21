//! Flash-sale spike: open many connections, then release every buyer at the same moment.
//!
//!   fs-loadgen --addr 127.0.0.1:8600 --product 1 --conns 2000 --users 20000 [--dup 0.1] [--max-secs 60]
//!
//! Each user buys once with its own X-User-Id and Idempotency-Key; a share of them (--dup) sends
//! the same request again right after (a double click). Connections are kept open (keep-alive)
//! and opened again when the server closes one. Prints one JSON line with the results.

use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpStream;
use tokio::sync::Barrier;

/// A request with no answer after this long counts as timed out (status 0 in the results).
const REQUEST_TIMEOUT: Duration = Duration::from_secs(30);

struct Args {
    addr: String,
    product: u32,
    conns: usize,
    users: u64,
    dup: f64,
    max_secs: f64,
    prefix: String,
}

fn args() -> Args {
    let mut a = Args { addr: "127.0.0.1:8600".into(), product: 1, conns: 1000, users: 10000, dup: 0.1, max_secs: 60.0, prefix: "u".into() };
    let v: Vec<String> = std::env::args().skip(1).collect();
    let mut i = 0;
    while i + 1 < v.len() {
        let (k, x) = (&v[i], &v[i + 1]);
        match k.as_str() {
            "--addr" => a.addr = x.clone(),
            "--product" => a.product = x.parse().unwrap(),
            "--conns" => a.conns = x.parse().unwrap(),
            "--users" => a.users = x.parse().unwrap(),
            "--dup" => a.dup = x.parse().unwrap(),
            "--max-secs" => a.max_secs = x.parse().unwrap(),
            "--prefix" => a.prefix = x.clone(),
            _ => panic!("unknown option {k}"),
        }
        i += 2;
    }
    a
}

/// One answer: status, latency (µs), when it came (µs after the start), body kind.
#[derive(Clone, Copy)]
struct Hit {
    status: u16,
    micros: u32,
    at: u64,
    kind: u8, // 0 other, 1 sold_out, 2 already_bought, 3 busy, 4 replay
}

async fn connect(addr: &str) -> Option<TcpStream> {
    for attempt in 0..20 {
        if let Ok(s) = TcpStream::connect(addr).await {
            let _ = s.set_nodelay(true);
            return Some(s);
        }
        tokio::time::sleep(Duration::from_millis(20 + 30 * attempt)).await;
    }
    None
}

/// Sends one request, reads one response. Err = the connection is gone (open a new one).
async fn exchange(s: &mut TcpStream, req: &[u8], buf: &mut Vec<u8>) -> Result<(u16, Vec<u8>, bool), ()> {
    s.write_all(req).await.map_err(|_| ())?;
    buf.clear();
    let mut tmp = [0u8; 8192];
    // headers
    let head_end = loop {
        if let Some(p) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
            break p + 4;
        }
        let n = s.read(&mut tmp).await.map_err(|_| ())?;
        if n == 0 {
            return Err(());
        }
        buf.extend_from_slice(&tmp[..n]);
    };
    let head = String::from_utf8_lossy(&buf[..head_end]).to_ascii_lowercase();
    let status: u16 = head.split_whitespace().nth(1).and_then(|x| x.parse().ok()).ok_or(())?;
    let close = head.contains("\r\nconnection: close");
    let mut body = buf[head_end..].to_vec();
    if let Some(cl) = head.split("\r\ncontent-length:").nth(1) {
        let len: usize = cl.split("\r\n").next().unwrap().trim().parse().map_err(|_| ())?;
        while body.len() < len {
            let n = s.read(&mut tmp).await.map_err(|_| ())?;
            if n == 0 {
                return Err(());
            }
            body.extend_from_slice(&tmp[..n]);
        }
        body.truncate(len);
    } else if head.contains("transfer-encoding: chunked") {
        // read until the last chunk
        while !body.windows(5).any(|w| w == b"0\r\n\r\n") {
            let n = s.read(&mut tmp).await.map_err(|_| ())?;
            if n == 0 {
                return Err(());
            }
            body.extend_from_slice(&tmp[..n]);
        }
    }
    Ok((status, body, close))
}

fn kind(body: &[u8], replay: bool) -> u8 {
    let has = |x: &[u8]| body.windows(x.len()).any(|w| w == x);
    if replay {
        4
    } else if has(b"\"sold_out\"") {
        1
    } else if has(b"\"already_bought\"") {
        2
    } else if has(b"\"busy\"") {
        3
    } else {
        0
    }
}

fn pct(v: &mut [u32], p: f64) -> f64 {
    if v.is_empty() {
        return 0.0;
    }
    v.sort_unstable();
    let i = ((v.len() as f64 - 1.0) * p).round() as usize;
    v[i] as f64 / 1000.0
}

#[tokio::main]
async fn main() {
    let a = Arc::new(args());
    let next = Arc::new(AtomicU64::new(0));
    let stop = Arc::new(AtomicBool::new(false));
    let conn_errors = Arc::new(AtomicU64::new(0));
    let reconnects = Arc::new(AtomicU64::new(0));
    // 1. open every connection first
    let t_conn = Instant::now();
    let mut opened = Vec::with_capacity(a.conns);
    let mut pending = Vec::new();
    for _ in 0..a.conns {
        let addr = a.addr.clone();
        pending.push(tokio::spawn(async move { connect(&addr).await }));
        if pending.len() == 200 {
            for p in pending.drain(..) {
                opened.push(p.await.unwrap());
            }
        }
    }
    for p in pending {
        opened.push(p.await.unwrap());
    }
    let ok_conns = opened.iter().filter(|c| c.is_some()).count();
    let connect_secs = t_conn.elapsed().as_secs_f64();
    // 2. release everyone at once
    let barrier = Arc::new(Barrier::new(ok_conns + 1));
    let mut tasks = Vec::new();
    let start = Arc::new(std::sync::OnceLock::<Instant>::new());
    for c in opened.into_iter().flatten() {
        let (a, next, stop, barrier, start, conn_errors, reconnects) =
            (a.clone(), next.clone(), stop.clone(), barrier.clone(), start.clone(), conn_errors.clone(), reconnects.clone());
        tasks.push(tokio::spawn(async move {
            let mut s = Some(c);
            let mut hits: Vec<Hit> = Vec::new();
            let mut buf = Vec::with_capacity(4096);
            barrier.wait().await;
            let t0 = *start.get().unwrap();
            // a small per-connection random source (xorshift), seeded from the address of buf
            let mut rnd = (buf.as_ptr() as u64) | 1;
            loop {
                if stop.load(Ordering::Relaxed) {
                    break;
                }
                let u = next.fetch_add(1, Ordering::Relaxed);
                if u >= a.users {
                    break;
                }
                rnd ^= rnd << 13;
                rnd ^= rnd >> 7;
                rnd ^= rnd << 17;
                let times = if (rnd % 10_000) as f64 / 10_000.0 < a.dup { 2 } else { 1 };
                let req = format!(
                    "POST /api/products/{}/buy HTTP/1.1\r\nHost: {}\r\nX-User-Id: {}{}\r\nIdempotency-Key: k-{}\r\nContent-Length: 0\r\n\r\n",
                    a.product, a.addr, a.prefix, u, u
                );
                for n in 0..times {
                    let mut tries = 0;
                    loop {
                        if s.is_none() {
                            match connect(&a.addr).await {
                                Some(c) => {
                                    reconnects.fetch_add(1, Ordering::Relaxed);
                                    s = Some(c)
                                }
                                None => {
                                    conn_errors.fetch_add(1, Ordering::Relaxed);
                                    break;
                                }
                            }
                        }
                        let t = Instant::now();
                        let answer = tokio::time::timeout(REQUEST_TIMEOUT, exchange(s.as_mut().unwrap(), req.as_bytes(), &mut buf)).await;
                        let Ok(answer) = answer else {
                            // no answer in time: count it (status 0) and drop the connection
                            hits.push(Hit { status: 0, micros: t.elapsed().as_micros() as u32, at: t0.elapsed().as_micros() as u64, kind: 0 });
                            s = None;
                            break;
                        };
                        match answer {
                            Ok((status, body, close)) => {
                                hits.push(Hit {
                                    status,
                                    micros: t.elapsed().as_micros().min(u32::MAX as u128) as u32,
                                    at: t0.elapsed().as_micros() as u64,
                                    kind: kind(&body, n == 1 && status != 503),
                                });
                                if close {
                                    s = None;
                                }
                                break;
                            }
                            Err(()) => {
                                // the request may or may not have reached the server: sending it
                                // again with the same Idempotency-Key is safe, that is the point
                                s = None;
                                tries += 1;
                                if tries > 3 {
                                    conn_errors.fetch_add(1, Ordering::Relaxed);
                                    break;
                                }
                            }
                        }
                    }
                }
                if t0.elapsed().as_secs_f64() > a.max_secs {
                    stop.store(true, Ordering::Relaxed);
                }
            }
            hits
        }));
    }
    start.set(Instant::now()).unwrap();
    barrier.wait().await;
    let mut all: Vec<Hit> = Vec::new();
    for t in tasks {
        all.extend(t.await.unwrap());
    }
    let total_secs = start.get().unwrap().elapsed().as_secs_f64();
    // 3. results
    let count = |f: &dyn Fn(&Hit) -> bool| all.iter().filter(|h| f(h)).count();
    let paid = count(&|h| h.status == 201);
    let last_paid = all.iter().filter(|h| h.status == 201).map(|h| h.at).max().unwrap_or(0) as f64 / 1e6;
    let first_sold_out = all.iter().filter(|h| h.kind == 1).map(|h| h.at).min().map(|x| x as f64 / 1e6);
    let mut lat_all: Vec<u32> = all.iter().map(|h| h.micros).collect();
    let mut lat_paid: Vec<u32> = all.iter().filter(|h| h.status == 201).map(|h| h.micros).collect();
    let mut lat_reject: Vec<u32> = all.iter().filter(|h| h.status == 409).map(|h| h.micros).collect();
    let mut statuses: Vec<(u16, usize)> = Vec::new();
    for h in &all {
        match statuses.iter_mut().find(|(s, _)| *s == h.status) {
            Some(e) => e.1 += 1,
            None => statuses.push((h.status, 1)),
        }
    }
    statuses.sort();
    let st = statuses.iter().map(|(s, n)| format!("\"{s}\": {n}")).collect::<Vec<_>>().join(", ");
    println!(
        "{{\"conns\": {}, \"conns_opened\": {}, \"connect_secs\": {:.2}, \"users\": {}, \"requests\": {}, \"seconds\": {:.3}, \
         \"paid\": {}, \"last_paid_secs\": {:.3}, \"first_sold_out_secs\": {}, \"orders_per_sec\": {:.1}, \"req_per_sec\": {:.1}, \
         \"p50_ms\": {:.2}, \"p99_ms\": {:.2}, \"max_ms\": {:.2}, \"paid_p50_ms\": {:.2}, \"paid_p99_ms\": {:.2}, \
         \"reject_p50_ms\": {:.2}, \"reject_p99_ms\": {:.2}, \"status\": {{{}}}, \"sold_out\": {}, \"already_bought\": {}, \
         \"busy\": {}, \"replays\": {}, \"conn_errors\": {}, \"reconnects\": {}}}",
        a.conns,
        ok_conns,
        connect_secs,
        a.users,
        all.len(),
        total_secs,
        paid,
        last_paid,
        first_sold_out.map(|x| format!("{x:.3}")).unwrap_or("null".into()),
        if last_paid > 0.0 { paid as f64 / last_paid } else { 0.0 },
        all.len() as f64 / total_secs,
        pct(&mut lat_all, 0.5),
        pct(&mut lat_all, 0.99),
        pct(&mut lat_all, 1.0),
        pct(&mut lat_paid, 0.5),
        pct(&mut lat_paid, 0.99),
        pct(&mut lat_reject, 0.5),
        pct(&mut lat_reject, 0.99),
        st,
        count(&|h| h.kind == 1),
        count(&|h| h.kind == 2),
        count(&|h| h.kind == 3),
        count(&|h| h.kind == 4),
        conn_errors.load(Ordering::Relaxed),
        reconnects.load(Ordering::Relaxed),
    );
}
