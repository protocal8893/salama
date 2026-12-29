//! `app.images(...)`: automatic image optimisation.
//!
//! GET <prefix>/<path>?w=<width>[&v=<version>]
//!   * <path> is a file under `directory`, or `<host>/<path>` of an allowed remote host
//!     (fetched once over HTTPS by a Python function given by `app.images`, then kept on disk)
//!   * the width is snapped up to a fixed list (a client cannot make endless variants), never
//!     enlarges, and is capped at the largest width
//!   * the format follows the Accept header (best one the build can encode), `Vary: Accept`
//!   * EXIF orientation applied, metadata dropped by re-encoding; if the result is not smaller
//!     than the original (and no resizing was needed) the original is sent
//!   * results kept in memory (LRU by bytes) and on disk; concurrent misses of one variant share
//!     one transform; transforms run on a bounded set of blocking threads
//!   * strong ETag / 304; `v=` in the URL means the URL changes when the image does: immutable

use std::collections::HashMap;
use std::io::Cursor;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering::Relaxed};
use std::sync::{Arc, Mutex, RwLock};

use bytes::Bytes;
use hyper::body::Incoming;
use hyper::header::{HeaderValue, ACCEPT, CACHE_CONTROL, CONTENT_LENGTH, CONTENT_TYPE, ETAG, IF_NONE_MATCH, VARY};
use hyper::{Method, Request, StatusCode};
use pyo3::prelude::*;
use pyo3::types::PyBytes;

use crate::{full, json_error, percent_decode, Resp};

/// Widths a request can get (`?w=` is rounded up to one of these).
pub const WIDTHS: [u32; 10] = [32, 64, 128, 256, 384, 512, 768, 1024, 1536, 2048];
const JPEG_QUALITY: u8 = 78;

/// Best format the client takes (from Accept), part of the cache key.
#[derive(Clone, Copy, PartialEq, Eq, Hash, Debug)]
pub enum Want {
    Avif,
    Webp,
    Classic,
    /// JPEG whatever the source (only from image_transform)
    Jpeg,
}

impl Want {
    fn tag(self) -> &'static str {
        match self {
            Want::Avif => "avif",
            Want::Webp => "webp",
            Want::Classic => "-",
            Want::Jpeg => "jpeg",
        }
    }
}

/// Encoder settings (chosen for photos and artwork; nothing to tune per image).
const WEBP_QUALITY: f32 = 75.0;
const AVIF_QUALITY: f32 = 62.0;
const AVIF_SPEED: u8 = 8;

pub struct Variant {
    body: Bytes,
    ctype: &'static str,
    etag: HeaderValue,
    last_used: AtomicU64,
}

type Shared<T> = Arc<tokio::sync::OnceCell<Result<T, (StatusCode, String)>>>;

pub struct ImageMount {
    prefix: String,
    root: Option<PathBuf>,
    sources: Vec<String>,
    cache_dir: Option<PathBuf>,
    fetch: Option<Py<PyAny>>,
    max_pixels: u64,
    max_source_bytes: usize,
    memory_max: usize,
    memory: RwLock<HashMap<String, Arc<Variant>>>,
    memory_bytes: AtomicUsize,
    tick: AtomicU64,
    inflight: Mutex<HashMap<String, Shared<Arc<Variant>>>>,
    originals: Mutex<HashMap<String, Shared<Bytes>>>,
    workers: tokio::sync::Semaphore,
    avif_workers: tokio::sync::Semaphore,
    avif_pending: Mutex<std::collections::HashSet<String>>,
    pub stats: [AtomicU64; 4], // memory hits, disk hits, transforms, errors
}

static MOUNTS: RwLock<Vec<Arc<ImageMount>>> = RwLock::new(Vec::new());
static ANY: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);

/// images_configure(mounts): [(prefix, directory, sources, cache_dir, fetch, max_pixels, max_source_bytes, memory_bytes)]
#[pyfunction]
#[allow(clippy::type_complexity)]
pub fn images_configure(
    mounts: Vec<(String, Option<String>, Vec<String>, Option<String>, Option<Py<PyAny>>, u64, usize, usize)>,
) -> PyResult<()> {
    let threads = std::thread::available_parallelism().map(|n| n.get()).unwrap_or(2);
    let mut out = Vec::new();
    for (prefix, dir, sources, cache_dir, fetch, max_pixels, max_source_bytes, memory_max) in mounts {
        let root = match dir {
            Some(d) => Some(std::fs::canonicalize(&d).map_err(|e| {
                pyo3::exceptions::PyValueError::new_err(format!("images: directory {d:?}: {e}"))
            })?),
            None => None,
        };
        let cache_dir = cache_dir.map(PathBuf::from);
        if let Some(c) = &cache_dir {
            std::fs::create_dir_all(c)
                .map_err(|e| pyo3::exceptions::PyValueError::new_err(format!("images: cache_dir: {e}")))?;
        }
        out.push(Arc::new(ImageMount {
            prefix: prefix.trim_end_matches('/').to_owned() + "/",
            root,
            sources: sources.into_iter().map(|s| s.to_ascii_lowercase()).collect(),
            cache_dir,
            fetch,
            max_pixels,
            max_source_bytes,
            memory_max,
            memory: RwLock::new(HashMap::new()),
            memory_bytes: AtomicUsize::new(0),
            tick: AtomicU64::new(0),
            inflight: Mutex::new(HashMap::new()),
            originals: Mutex::new(HashMap::new()),
            workers: tokio::sync::Semaphore::new((threads / 2).max(1)),
            avif_workers: tokio::sync::Semaphore::new((threads / 4).max(1)),
            avif_pending: Mutex::new(Default::default()),
            stats: Default::default(),
        }));
    }
    ANY.store(!out.is_empty(), Relaxed);
    *MOUNTS.write().unwrap() = out;
    Ok(())
}

/// images_stats() -> [(prefix, memory_hits, disk_hits, transforms, errors, memory_entries, memory_bytes)]
#[pyfunction]
pub fn images_stats() -> Vec<(String, u64, u64, u64, u64, usize, usize)> {
    MOUNTS
        .read()
        .unwrap()
        .iter()
        .map(|m| {
            (
                m.prefix.clone(),
                m.stats[0].load(Relaxed),
                m.stats[1].load(Relaxed),
                m.stats[2].load(Relaxed),
                m.stats[3].load(Relaxed),
                m.memory.read().unwrap().len(),
                m.memory_bytes.load(Relaxed),
            )
        })
        .collect()
}

/// image_transform(data, width=None, format="auto", max_pixels=40_000_000) -> (bytes, content_type)
/// The same conversion the image mount does, for uploads or build scripts. format: "avif",
/// "webp", "jpeg" or "auto" (JPEG, or PNG for PNG/transparent sources). Releases the GIL.
#[pyfunction]
#[pyo3(signature = (data, width = None, format = "auto", max_pixels = 40_000_000))]
pub fn image_transform<'py>(
    py: Python<'py>,
    data: &[u8],
    width: Option<u32>,
    format: &str,
    max_pixels: u64,
) -> PyResult<(Bound<'py, PyBytes>, &'static str)> {
    let want = match format {
        "avif" => Want::Avif,
        "webp" => Want::Webp,
        "jpeg" | "jpg" => Want::Jpeg,
        "auto" => Want::Classic,
        other => return Err(pyo3::exceptions::PyValueError::new_err(format!("format {other:?}: use avif, webp, jpeg or auto"))),
    };
    let data = data.to_vec();
    let out = py.detach(move || transform(&data, width.unwrap_or(u32::MAX), want, max_pixels));
    match out {
        Ok((b, ct)) => Ok((PyBytes::new(py, &b), ct)),
        Err((_, msg)) => Err(pyo3::exceptions::PyValueError::new_err(msg)),
    }
}

/// File name for Content-Disposition: last path segment, extension matching the content type,
/// characters other than [A-Za-z0-9._-] replaced so the header needs no quoting rules.
fn save_name(rel: &str, ctype: &str) -> String {
    let last = rel.rsplit('/').next().unwrap_or("image");
    let stem = match last.rfind('.') {
        Some(i) if i > 0 => &last[..i],
        _ => last,
    };
    let stem: String = stem
        .chars()
        .take(100)
        .map(|c| if c.is_ascii_alphanumeric() || c == '-' || c == '_' || c == '.' { c } else { '_' })
        .collect();
    let ext = match ctype {
        "image/avif" => "avif",
        "image/webp" => "webp",
        "image/png" => "png",
        "image/gif" => "gif",
        _ => "jpg",
    };
    format!("{}.{ext}", if stem.is_empty() { "image" } else { &stem })
}

/// The mount serving this path, if any.
pub fn mount_for(path: &str) -> Option<Arc<ImageMount>> {
    if !ANY.load(Relaxed) {
        return None;
    }
    MOUNTS
        .read()
        .unwrap().iter().find(|m| path.starts_with(&m.prefix)).cloned()
}

fn err(status: StatusCode, msg: &str) -> (StatusCode, String) {
    (status, msg.to_owned())
}

/// Path checks: plain relative segments only.
fn clean_rel(rel: &str) -> Option<Vec<&str>> {
    if rel.is_empty() || rel.len() > 1024 || rel.contains('\\') || rel.contains('\0') || rel.contains(':') {
        return None;
    }
    let segs: Vec<&str> = rel.split('/').collect();
    for s in &segs {
        if s.is_empty() || s.starts_with('.') || s.ends_with('.') || s.ends_with(' ') {
            return None;
        }
    }
    Some(segs)
}

fn snap_width(w: Option<u32>) -> u32 {
    match w {
        None => *WIDTHS.last().unwrap(),
        Some(w) => *WIDTHS.iter().find(|&&x| x >= w).unwrap_or(WIDTHS.last().unwrap()),
    }
}

fn query_param<'a>(q: &'a str, name: &str) -> Option<&'a str> {
    q.split('&').find_map(|kv| kv.strip_prefix(name).and_then(|r| r.strip_prefix('=')))
}

/// The best format the client accepts (q=0 means "not accepted").
fn wanted(req: &Request<Incoming>) -> Want {
    let mut avif = false;
    let mut webp = false;
    for v in req.headers().get_all(ACCEPT).iter().filter_map(|v| v.to_str().ok()) {
        for item in v.split(',') {
            let mut parts = item.split(';');
            let t = parts.next().unwrap_or("").trim();
            let refused = parts.any(|p| {
                let p = p.trim();
                p.strip_prefix("q=").is_some_and(|q| q.trim().parse::<f32>().is_ok_and(|q| q <= 0.0))
            });
            if refused {
                continue;
            }
            avif |= t.eq_ignore_ascii_case("image/avif");
            webp |= t.eq_ignore_ascii_case("image/webp");
        }
    }
    if avif {
        Want::Avif
    } else if webp {
        Want::Webp
    } else {
        Want::Classic
    }
}

fn etag_of(body: &[u8]) -> HeaderValue {
    use std::hash::{Hash, Hasher};
    let mut h = std::collections::hash_map::DefaultHasher::new();
    body.hash(&mut h);
    HeaderValue::from_str(&format!("\"i{:016x}{:x}\"", h.finish(), body.len())).unwrap()
}

fn hash_name(key: &str) -> String {
    use std::hash::{Hash, Hasher};
    let mut h = std::collections::hash_map::DefaultHasher::new();
    key.hash(&mut h);
    let a = h.finish();
    key.len().hash(&mut h);
    format!("{a:016x}{:08x}", h.finish() as u32)
}

pub async fn handle(m: Arc<ImageMount>, req: Request<Incoming>) -> Resp {
    if req.method() != Method::GET && req.method() != Method::HEAD {
        return json_error(StatusCode::METHOD_NOT_ALLOWED, "Method Not Allowed");
    }
    let path = percent_decode(req.uri().path());
    let rel = &path[m.prefix.len()..];
    let Some(segs) = clean_rel(rel) else {
        return json_error(StatusCode::NOT_FOUND, "Not Found");
    };
    let query = req.uri().query().unwrap_or("");
    let width = match query_param(query, "w") {
        None => None,
        Some(v) => match v.parse::<u32>() {
            Ok(w) if w > 0 => Some(w),
            _ => return json_error(StatusCode::UNPROCESSABLE_ENTITY, "w must be a positive whole number"),
        },
    };
    let width = snap_width(width);
    let versioned = query_param(query, "v").is_some_and(|v| !v.is_empty());
    let want = wanted(&req);
    let remote = segs.len() > 1 && m.sources.iter().any(|s| s.eq_ignore_ascii_case(segs[0]));
    let rel = rel.to_owned();
    let key = format!("{rel}\n{width}\n{}", want.tag());

    let mut hit = m.memory.read().unwrap().get(&key).cloned();
    let (mut want, mut key, mut interim) = (want, key, false);
    if want == Want::Avif && hit.is_none() {
        // AVIF is slow to make (about a second per poster): make it in the background and send
        // WebP meanwhile (with a short cache time, so the browser asks again for the AVIF)
        hit = from_disk(&m, &key).await;
        if hit.is_none() {
            if m.avif_pending.lock().unwrap().insert(key.clone()) {
                let (m2, rel2, key2) = (m.clone(), rel.clone(), key.clone());
                tokio::spawn(async move {
                    let _ = produce(m2.clone(), rel2, remote, width, Want::Avif, key2.clone(), true).await;
                    m2.avif_pending.lock().unwrap().remove(&key2);
                });
            }
            want = Want::Webp;
            key = format!("{rel}\n{width}\n{}", want.tag());
            interim = true;
            hit = m.memory.read().unwrap().get(&key).cloned();
        }
    }
    let v = match hit {
        Some(v) => {
            v.last_used.store(m.tick.fetch_add(1, Relaxed), Relaxed);
            m.stats[0].fetch_add(1, Relaxed);
            Ok(v)
        }
        None => {
            let cell = m.inflight.lock().unwrap().entry(key.clone()).or_default().clone();
            let r = cell
                .get_or_init(|| async {
                    // another request may have finished this variant after the look above
                    let made = m.memory.read().unwrap().get(&key).cloned();
                    match made {
                        Some(v) => Ok(v),
                        None => produce(m.clone(), rel.clone(), remote, width, want, key.clone(), false).await,
                    }
                })
                .await
                .clone();
            // only our own cell: a later request may have started a new one
            let mut inflight = m.inflight.lock().unwrap();
            if inflight.get(&key).is_some_and(|c| Arc::ptr_eq(c, &cell)) {
                inflight.remove(&key);
            }
            drop(inflight);
            r
        }
    };
    let v = match v {
        Ok(v) => v,
        Err((status, msg)) => return json_error(status, &msg),
    };
    let not_modified = req
        .headers()
        .get_all(IF_NONE_MATCH)
        .iter()
        .filter_map(|h| h.to_str().ok())
        .flat_map(|h| h.split(','))
        .any(|t| t.trim() == "*" || t.trim().trim_start_matches("W/") == v.etag.to_str().unwrap_or(""));
    let head = req.method() == Method::HEAD;
    let body = if not_modified || head { Bytes::new() } else { v.body.clone() };
    let mut r = Resp::new(full(body));
    if not_modified {
        *r.status_mut() = StatusCode::NOT_MODIFIED;
    }
    let h = r.headers_mut();
    if !not_modified {
        h.insert(CONTENT_TYPE, HeaderValue::from_static(v.ctype));
        h.insert(CONTENT_LENGTH, HeaderValue::from(v.body.len()));
        // "Save image as" names the file after the URL (poster.jpg) although the body may be AVIF
        // or WebP: give it the name with the real extension
        if let Ok(cd) = HeaderValue::from_str(&format!("inline; filename=\"{}\"", save_name(&rel, v.ctype))) {
            h.insert(hyper::header::CONTENT_DISPOSITION, cd);
        }
    }
    h.insert(ETAG, v.etag.clone());
    h.insert(VARY, HeaderValue::from_static("Accept"));
    h.insert(
        CACHE_CONTROL,
        HeaderValue::from_static(if interim {
            "public, max-age=60"
        } else if versioned {
            "public, max-age=31536000, immutable"
        } else {
            "public, max-age=86400, stale-while-revalidate=604800"
        }),
    );
    r
}

/// Make one variant: from disk, or from the original (fetched or read once).
async fn produce(
    m: Arc<ImageMount>,
    rel: String,
    remote: bool,
    width: u32,
    want: Want,
    key: String,
    background: bool,
) -> Result<Arc<Variant>, (StatusCode, String)> {
    if let Some(v) = from_disk(&m, &key).await {
        return Ok(v);
    }
    let disk = m.cache_dir.as_ref().map(|d| d.join(format!("v1-{}", hash_name(&key))));
    let original = original(m.clone(), rel.clone(), remote).await?;
    let pool = if background { &m.avif_workers } else { &m.workers };
    let permit = pool.acquire().await.map_err(|_| err(StatusCode::SERVICE_UNAVAILABLE, "shutting down"))?;
    let max_pixels = m.max_pixels;
    let out = tokio::task::spawn_blocking(move || transform(&original, width, want, max_pixels))
        .await
        .map_err(|_| err(StatusCode::INTERNAL_SERVER_ERROR, "image transform failed"));
    drop(permit);
    finish(&m, key, disk, out)
}

async fn from_disk(m: &ImageMount, key: &str) -> Option<Arc<Variant>> {
    let disk = m.cache_dir.as_ref().map(|d| d.join(format!("v1-{}", hash_name(key))));
    if let Some(p) = &disk {
        if let Ok(data) = tokio::fs::read(p).await {
            // file = content type line + body
            if let Some(nl) = data.iter().position(|&b| b == b'\n') {
                let ctype = match &data[..nl] {
                    b"image/jpeg" => Some("image/jpeg"),
                    b"image/png" => Some("image/png"),
                    b"image/webp" => Some("image/webp"),
                    b"image/gif" => Some("image/gif"),
                    b"image/avif" => Some("image/avif"),
                    _ => None,
                };
                if let Some(ctype) = ctype {
                    m.stats[1].fetch_add(1, Relaxed);
                    let body = Bytes::copy_from_slice(&data[nl + 1..]);
                    return Some(remember(m, key.to_owned(), body, ctype));
                }
            }
        }
    }
    None
}

type Transformed = Result<Result<(Bytes, &'static str), (StatusCode, String)>, (StatusCode, String)>;

fn finish(m: &ImageMount, key: String, disk: Option<PathBuf>, out: Transformed) -> Result<Arc<Variant>, (StatusCode, String)> {
    let (body, ctype) = match out {
        Ok(Ok(x)) => x,
        Ok(Err(e)) | Err(e) => {
            m.stats[3].fetch_add(1, Relaxed);
            return Err(e);
        }
    };
    m.stats[2].fetch_add(1, Relaxed);
    if let Some(p) = disk {
        let mut data = Vec::with_capacity(body.len() + 16);
        data.extend_from_slice(ctype.as_bytes());
        data.push(b'\n');
        data.extend_from_slice(&body);
        let tmp = p.with_extension(format!("tmp{}", std::process::id()));
        if std::fs::write(&tmp, &data).is_ok() && std::fs::rename(&tmp, &p).is_err() {
            let _ = std::fs::remove_file(&tmp);
        }
    }
    Ok(remember(m, key, body, ctype))
}

fn remember(m: &ImageMount, key: String, body: Bytes, ctype: &'static str) -> Arc<Variant> {
    let v = Arc::new(Variant {
        etag: etag_of(&body),
        body,
        ctype,
        last_used: AtomicU64::new(m.tick.fetch_add(1, Relaxed)),
    });
    let size = v.body.len() + key.len() + 128;
    if size > m.memory_max / 8 {
        return v; // too big to keep in memory (still on disk)
    }
    let mut mem = m.memory.write().unwrap();
    if m.memory_bytes.load(Relaxed) + size > m.memory_max {
        // drop the least recently used quarter at once
        let mut all: Vec<(u64, String, usize)> =
            mem.iter().map(|(k, v)| (v.last_used.load(Relaxed), k.clone(), v.body.len() + k.len() + 128)).collect();
        all.sort_unstable_by_key(|t| t.0);
        let target = m.memory_max * 3 / 4;
        for (_, k, s) in all {
            if m.memory_bytes.load(Relaxed) + size <= target {
                break;
            }
            if mem.remove(&k).is_some() {
                m.memory_bytes.fetch_sub(s, Relaxed);
            }
        }
    }
    if let Some(old) = mem.insert(key.clone(), v.clone()) {
        m.memory_bytes.fetch_sub(old.body.len() + key.len() + 128, Relaxed);
    }
    m.memory_bytes.fetch_add(size, Relaxed);
    v
}

/// The original bytes: a local file, or a remote one fetched once (shared by concurrent requests).
async fn original(m: Arc<ImageMount>, rel: String, remote: bool) -> Result<Bytes, (StatusCode, String)> {
    let cell = m.originals.lock().unwrap().entry(rel.clone()).or_default().clone();
    let r = cell.get_or_init(|| load_original(m.clone(), rel.clone(), remote)).await.clone();
    m.originals.lock().unwrap().remove(&rel);
    r
}

async fn load_original(m: Arc<ImageMount>, rel: String, remote: bool) -> Result<Bytes, (StatusCode, String)> {
    if !remote {
        let root = m.root.as_ref().ok_or_else(|| err(StatusCode::NOT_FOUND, "Not Found"))?;
        let p = root.join(Path::new(&rel));
        let p = tokio::fs::canonicalize(&p).await.map_err(|_| err(StatusCode::NOT_FOUND, "Not Found"))?;
        if !p.starts_with(root) {
            return Err(err(StatusCode::NOT_FOUND, "Not Found"));
        }
        let meta = tokio::fs::metadata(&p).await.map_err(|_| err(StatusCode::NOT_FOUND, "Not Found"))?;
        if !meta.is_file() {
            return Err(err(StatusCode::NOT_FOUND, "Not Found"));
        }
        if meta.len() as usize > m.max_source_bytes {
            return Err(err(StatusCode::PAYLOAD_TOO_LARGE, "image file too large"));
        }
        return tokio::fs::read(&p).await.map(Bytes::from).map_err(|_| err(StatusCode::NOT_FOUND, "Not Found"));
    }
    // remote: kept on disk after the first fetch
    let disk = m.cache_dir.as_ref().map(|d| d.join(format!("src-{}", hash_name(&rel))));
    if let Some(p) = &disk {
        if let Ok(b) = tokio::fs::read(p).await {
            return Ok(Bytes::from(b));
        }
    }
    let Some(fetch) = m.fetch.as_ref().map(|f| Python::attach(|py| f.clone_ref(py))) else {
        return Err(err(StatusCode::NOT_FOUND, "Not Found"));
    };
    let url = format!("https://{rel}");
    let max = m.max_source_bytes;
    let got = tokio::task::spawn_blocking(move || {
        Python::attach(|py| -> Result<Vec<u8>, (StatusCode, String)> {
            match fetch.call1(py, (url, max)) {
                Ok(b) => match b.bind(py).cast::<PyBytes>() {
                    Ok(b) => Ok(b.as_bytes().to_vec()),
                    Err(_) => Err(err(StatusCode::BAD_GATEWAY, "image source gave no bytes")),
                },
                Err(e) => {
                    let msg = e.value(py).to_string();
                    // the fetcher raises LookupError for 404s, anything else is the source's fault
                    let status = if e.is_instance_of::<pyo3::exceptions::PyLookupError>(py) {
                        StatusCode::NOT_FOUND
                    } else {
                        StatusCode::BAD_GATEWAY
                    };
                    Err((status, format!("image source: {msg}")))
                }
            }
        })
    })
    .await
    .map_err(|_| err(StatusCode::BAD_GATEWAY, "image fetch failed"))??;
    if got.len() > max {
        return Err(err(StatusCode::PAYLOAD_TOO_LARGE, "image file too large"));
    }
    if let Some(p) = disk {
        let tmp = p.with_extension(format!("tmp{}", std::process::id()));
        if tokio::fs::write(&tmp, &got).await.is_ok() && tokio::fs::rename(&tmp, &p).await.is_err() {
            let _ = tokio::fs::remove_file(&tmp).await;
        }
    }
    Ok(Bytes::from(got))
}

/// Decode, orient, shrink, encode. Runs on a blocking thread.
pub fn transform(src: &[u8], width: u32, want: Want, max_pixels: u64) -> Result<(Bytes, &'static str), (StatusCode, String)> {
    use image::{DynamicImage, ImageDecoder, ImageFormat, ImageReader};

    let bad = |e: image::ImageError| match e {
        image::ImageError::Limits(_) => err(StatusCode::PAYLOAD_TOO_LARGE, "image too large"),
        _ => err(StatusCode::UNPROCESSABLE_ENTITY, "not a supported image"),
    };
    let unsupported = || err(StatusCode::UNPROCESSABLE_ENTITY, "not a supported image");
    let mut reader = ImageReader::new(Cursor::new(src)).with_guessed_format().map_err(|_| unsupported())?;
    let format = reader.format().ok_or_else(unsupported)?;
    let original_type = match format {
        ImageFormat::Jpeg => "image/jpeg",
        ImageFormat::Png => "image/png",
        ImageFormat::WebP => "image/webp",
        ImageFormat::Gif => "image/gif",
        _ => return Err(unsupported()),
    };
    let mut limits = image::Limits::default();
    limits.max_image_width = Some(20_000);
    limits.max_image_height = Some(20_000);
    limits.max_alloc = Some(max_pixels.saturating_mul(8).max(64 << 20));
    reader.limits(limits);
    let mut dec = reader.into_decoder().map_err(bad)?;
    let (w0, h0) = dec.dimensions();
    if u64::from(w0) * u64::from(h0) > max_pixels {
        return Err(err(StatusCode::PAYLOAD_TOO_LARGE, "image has too many pixels"));
    }
    if format == ImageFormat::Gif {
        // animations are sent as they are (re-encoding would keep the first frame only)
        return Ok((Bytes::copy_from_slice(src), "image/gif"));
    }
    let orientation = dec.orientation().map_err(bad)?;
    let mut img = DynamicImage::from_decoder(dec).map_err(bad)?;
    img.apply_orientation(orientation);
    let alpha = img.color().has_alpha() && img.to_rgba8().pixels().any(|p| p.0[3] != 255);
    let (mut w, mut h) = (img.width(), img.height());
    let channels = if alpha { 4 } else { 3 };
    let mut px: Vec<u8> = if alpha { img.to_rgba8().into_raw() } else { img.to_rgb8().into_raw() };
    drop(img);
    let resized = width < w;
    if resized {
        use fast_image_resize as fr;
        let nh = ((u64::from(h) * u64::from(width) + u64::from(w) / 2) / u64::from(w)).max(1) as u32;
        let pt = if alpha { fr::PixelType::U8x4 } else { fr::PixelType::U8x3 };
        let src_img = fr::images::Image::from_vec_u8(w, h, px, pt).map_err(|_| unsupported())?;
        let mut dst = fr::images::Image::new(width, nh, pt);
        fr::Resizer::new()
            .resize(&src_img, &mut dst, &fr::ResizeOptions::new().resize_alg(fr::ResizeAlg::Convolution(fr::FilterType::CatmullRom)))
            .map_err(|_| unsupported())?;
        px = dst.into_vec();
        (w, h) = (width, nh);
    }
    let failed = |_| err(StatusCode::INTERNAL_SERVER_ERROR, "image encoding failed");
    let (buf, ctype): (Vec<u8>, &'static str) = match want {
        Want::Avif => {
            let enc = ravif::Encoder::new()
                .with_quality(AVIF_QUALITY)
                .with_alpha_quality(AVIF_QUALITY)
                .with_speed(AVIF_SPEED)
                .with_num_threads(Some(1));
            let out = if alpha {
                let p: Vec<ravif::RGBA8> = px.chunks_exact(4).map(|c| ravif::RGBA8::new(c[0], c[1], c[2], c[3])).collect();
                enc.encode_rgba(ravif::Img::new(&p[..], w as usize, h as usize))
            } else {
                let p: Vec<ravif::RGB8> = px.chunks_exact(3).map(|c| ravif::RGB8::new(c[0], c[1], c[2])).collect();
                enc.encode_rgb(ravif::Img::new(&p[..], w as usize, h as usize))
            };
            (out.map_err(failed)?.avif_file, "image/avif")
        }
        Want::Webp => {
            let enc = if alpha { webp::Encoder::from_rgba(&px, w, h) } else { webp::Encoder::from_rgb(&px, w, h) };
            (enc.encode(WEBP_QUALITY).to_vec(), "image/webp")
        }
        Want::Classic | Want::Jpeg => {
            let mut buf = Vec::with_capacity(px.len() / 8);
            if want == Want::Jpeg && alpha {
                px = px.chunks_exact(4).flat_map(|c| [c[0], c[1], c[2]]).collect();
            }
            let alpha = alpha && want != Want::Jpeg;
            let ct = if alpha { image::ExtendedColorType::Rgba8 } else { image::ExtendedColorType::Rgb8 };
            if want == Want::Classic && (alpha || format == ImageFormat::Png) {
                use image::ImageEncoder;
                image::codecs::png::PngEncoder::new_with_quality(
                    &mut buf,
                    image::codecs::png::CompressionType::Best,
                    image::codecs::png::FilterType::Adaptive,
                )
                .write_image(&px, w, h, ct)
                .map_err(bad)?;
                // an opaque PNG that is really a photo or painting (posters often are) is much
                // smaller as JPEG; drawings, text and screenshots compress well as PNG and stay PNG
                let mut jpg = Vec::new();
                if !alpha {
                    image::codecs::jpeg::JpegEncoder::new_with_quality(&mut jpg, JPEG_QUALITY)
                        .write_image(&px, w, h, ct)
                        .map_err(bad)?;
                }
                if !jpg.is_empty() && jpg.len() * 2 < buf.len() {
                    (jpg, "image/jpeg")
                } else {
                    (buf, "image/png")
                }
            } else {
                use image::ImageEncoder;
                image::codecs::jpeg::JpegEncoder::new_with_quality(&mut buf, JPEG_QUALITY)
                    .write_image(&px, w, h, ct)
                    .map_err(bad)?;
                (buf, "image/jpeg")
            }
        }
    };
    let _ = channels;
    // not smaller and nothing to shrink or rotate: the original is better, if the client takes it
    let client_takes_original = match want {
        Want::Jpeg => original_type == "image/jpeg",
        Want::Classic => original_type != "image/webp",
        _ => true,
    };
    if !resized && buf.len() >= src.len() && client_takes_original && orientation == image::metadata::Orientation::NoTransforms {
        return Ok((Bytes::copy_from_slice(src), original_type));
    }
    Ok((Bytes::from(buf), ctype))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn widths_snap_up_and_cap() {
        assert_eq!(snap_width(Some(1)), 32);
        assert_eq!(snap_width(Some(300)), 384);
        assert_eq!(snap_width(Some(384)), 384);
        assert_eq!(snap_width(Some(99_999)), 2048);
        assert_eq!(snap_width(None), 2048);
    }

    #[test]
    fn paths_are_plain() {
        for bad in ["", "../x.jpg", "a/../b.jpg", "a//b.jpg", ".env", "a/.git/x", "c:/x.jpg", "a\\b.jpg", "x.jpg.", "a/ "] {
            assert!(clean_rel(bad).is_none(), "{bad}");
        }
        assert!(clean_rel("posters/a b.jpg").is_some());
    }
}
