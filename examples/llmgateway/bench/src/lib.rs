//! Shared bits for the mock LLM and the stream load generator: HTTP/1.1 chunked decoding,
//! a log-bucket latency histogram, a tiny random source.

/// Decodes `Transfer-Encoding: chunked` as bytes arrive.
#[derive(Default)]
pub struct Dechunk {
    buf: Vec<u8>,
    state: State,
    pub done: bool,
}

#[derive(Default, Clone, Copy)]
enum State {
    #[default]
    Size,
    Data(usize),
    Crlf,
}

impl Dechunk {
    pub fn push(&mut self, data: &[u8], out: &mut Vec<u8>) -> Result<(), String> {
        self.buf.extend_from_slice(data);
        let mut pos = 0;
        while !self.done {
            let rest = &self.buf[pos..];
            match self.state {
                State::Size => {
                    let Some(p) = rest.windows(2).position(|w| w == b"\r\n") else { break };
                    let line = std::str::from_utf8(&rest[..p]).map_err(|_| "bad chunk size")?;
                    let size = usize::from_str_radix(line.split(';').next().unwrap().trim(), 16).map_err(|_| "bad chunk size")?;
                    pos += p + 2;
                    if size == 0 {
                        self.done = true;
                    } else {
                        self.state = State::Data(size);
                    }
                }
                State::Data(n) => {
                    if rest.is_empty() {
                        break;
                    }
                    let take = n.min(rest.len());
                    out.extend_from_slice(&rest[..take]);
                    pos += take;
                    self.state = if take < n { State::Data(n - take) } else { State::Crlf };
                }
                State::Crlf => {
                    if rest.len() < 2 {
                        break;
                    }
                    pos += 2;
                    self.state = State::Size;
                }
            }
        }
        self.buf.drain(..pos);
        Ok(())
    }
}

/// Latencies in microseconds, in buckets ~4% wide (no matter how many samples).
pub struct Hist {
    counts: Vec<u64>,
    pub n: u64,
    pub max: u64,
}

impl Default for Hist {
    fn default() -> Self {
        Hist { counts: vec![0; 600], n: 0, max: 0 }
    }
}

impl Hist {
    fn bucket(us: u64) -> usize {
        // 0..100 µs linear, then log-spaced (1.04x)
        if us < 100 {
            us as usize
        } else {
            (100.0 + ((us as f64 / 100.0).ln() / 1.04f64.ln())) as usize
        }
        .min(599)
    }
    fn value(b: usize) -> u64 {
        if b < 100 {
            b as u64
        } else {
            (100.0 * 1.04f64.powf((b - 100) as f64 + 0.5)) as u64
        }
    }
    pub fn add(&mut self, us: u64) {
        self.counts[Self::bucket(us)] += 1;
        self.n += 1;
        self.max = self.max.max(us);
    }
    pub fn merge(&mut self, o: &Hist) {
        for (a, b) in self.counts.iter_mut().zip(&o.counts) {
            *a += b;
        }
        self.n += o.n;
        self.max = self.max.max(o.max);
    }
    /// milliseconds at quantile q
    pub fn q(&self, q: f64) -> f64 {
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

pub struct Rng(pub u64);

impl Rng {
    pub fn next(&mut self) -> u64 {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        self.0
    }
    /// uniform in [0, 1)
    pub fn f(&mut self) -> f64 {
        (self.next() >> 11) as f64 / (1u64 << 53) as f64
    }
}

pub fn arg<T: std::str::FromStr>(name: &str, default: T) -> T {
    let v: Vec<String> = std::env::args().collect();
    v.iter()
        .position(|a| a == name)
        .and_then(|i| v.get(i + 1))
        .map(|x| x.parse().unwrap_or_else(|_| panic!("bad value for {name}")))
        .unwrap_or(default)
}

pub fn arg_str(name: &str, default: &str) -> String {
    arg(name, default.to_owned())
}
