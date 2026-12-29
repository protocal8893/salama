//! salama_core: Rust core for the Salama prototype.
//!
//! Python declares routes plus a "request plan" (which params each handler needs,
//! where they come from and their types). Everything except running the handler
//! happens here, in Rust: HTTP, routing, query/body parsing, validation (with a
//! FastAPI-style 422 before Python is touched) and JSON encoding of the result.

mod client;
mod form;
mod images;
mod pg;
mod stall;
mod stream;
mod tls;
mod ws;

use std::collections::HashMap;
use std::convert::Infallible;
use std::net::SocketAddr;
use std::sync::Arc;
use std::time::Duration;

use bytes::Bytes;
use http_body_util::{BodyExt, Full};
use hyper::body::Incoming;
use std::io::Write;
use std::time::UNIX_EPOCH;

use hyper::header::{
    HeaderMap, HeaderName, HeaderValue, ACCEPT_ENCODING, AGE, AUTHORIZATION, CACHE_CONTROL, COOKIE, PROXY_AUTHORIZATION,
    SET_COOKIE, CONTENT_ENCODING, CONTENT_LENGTH, CONTENT_TYPE,
    ETAG, IF_MODIFIED_SINCE, IF_NONE_MATCH, LAST_MODIFIED, ORIGIN, UPGRADE, VARY,
};
use hyper::server::conn::http1;
use hyper::service::service_fn;
use hyper::{Method, Request, Response, StatusCode};
use hyper_util::rt::TokioIo;
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyBytes, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple};
use serde_json::Value;
use tokio::net::TcpListener;

// ---------------------------------------------------------------- request plan

#[derive(Clone, Copy, PartialEq)]
enum Source {
    Path,
    Query,
    Header,
    Cookie,
    Body,
    /// a field or file of a form body
    Form,
    /// the whole request as a `salama.Request` object (slow path, used by middleware too)
    Request,
}

#[derive(Clone)]
enum Kind {
    Int,
    Float,
    Str,
    Bool,
    Any,
    /// any JSON object
    Dict,
    /// the inner kind, or null
    Optional(Box<Kind>),
    List(Box<Kind>),
    Model(Arc<Model>),
    /// ISO 8601 date (`date_only`) or datetime; `factory` (date/datetime.fromisoformat) builds the value
    Iso(Arc<IsoKind>),
    /// Enum or Literal: the allowed JSON values; `factory` (the Enum class) or None for Literal
    Choice(Arc<ChoiceKind>),
    /// an uploaded file as `UploadFile` (the class) / as bytes
    Upload(Arc<Py<PyAny>>),
    Bytes,
    /// a form field as it was sent, str or UploadFile: pydantic checks it
    FormAny(Arc<Py<PyAny>>),
    /// all form fields as [(name, str or UploadFile)]: a form model
    FormAll(Arc<Py<PyAny>>),
    /// ge/gt/le/lt and min/max length on top of another kind
    Constrained(Box<Kind>, Arc<Constraints>),
}

struct IsoKind {
    date_only: bool,
    factory: Py<PyAny>,
}

struct ChoiceKind {
    values: Vec<Value>,
    factory: Option<Py<PyAny>>,
}

#[derive(Default)]
struct Constraints {
    ge: Option<f64>,
    gt: Option<f64>,
    le: Option<f64>,
    lt: Option<f64>,
    min_len: Option<usize>,
    max_len: Option<usize>,
}

struct Field {
    name: String,
    kind: Kind,
    required: bool,
}

struct Model {
    fields: Vec<Field>,
    /// Python callable that turns the validated dict into the user's type
    /// (dataclass(**d), BaseModel.model_construct(**d)); None = plain dict.
    factory: Option<Py<PyAny>>,
    /// pydantic: `(bytes) -> instance`, strict; an error only means "let Rust look at it"
    parse: Option<Py<PyAny>>,
}

struct Param {
    name: String,
    /// its name in the request (`alias=`; same as `name` unless given)
    wire: String,
    /// `wire` as a key of the parsed headers (lower case, `_` for `-`)
    header_key: String,
    /// `Body(embed=True)`: a key of the body even when it is the only body parameter
    embed: bool,
    /// a later body parameter reads the same key, so this one must leave the value there
    shared: bool,
    source: Source,
    kind: Kind,
    required: bool,
    default: Option<Py<PyAny>>,
}

struct Route {
    /// has dependencies that run before a 422, or a route_class
    guard: bool,
    /// how long a `def` handler takes: decides if it runs in place (see SyncMode::Auto)
    cost: stall::Cost,
    /// argument names as a tuple of interned str, for a vectorcall
    kwnames: Py<PyTuple>,
    path: String,
    handler: Py<PyAny>,
    is_async: bool,
    params: Vec<Param>,
    needs_query: bool,
    /// some query param is a list (`?tag=a&tag=b`): collect every value, not just the first
    needs_query_multi: bool,
    needs_body: bool,
    /// the only body parameter, when pydantic can parse it alone
    parse_body: Option<usize>,
    needs_form: bool,
    needs_headers: bool,
    needs_request: bool,
    /// `cache=` seconds: GET responses kept in memory and served without Python
    cache_ttl: Option<Duration>,
    /// `vary=`: request headers that are part of the cache key
    vary: Vec<HeaderName>,
    /// a WebSocket route (`@app.websocket`)
    ws: Option<ws::WsCfg>,
}

struct App {
    watch: Arc<stall::Watch>,
    routers: HashMap<Method, matchit::Router<usize>>,
    routes: Vec<Route>,
    /// one per asyncio event loop: where requests for `async def` handlers wait for that loop
    loops: Vec<Py<LoopQueue>>,
    next_loop: std::sync::atomic::AtomicUsize,
    cors: Option<Cors>,
    guard: Option<Guard>,
    statics: Vec<StaticMount>,
    gzip: Option<Gzip>,
    limits: Limits,
    /// The route that answers what no other can (404, 405, 422), when the app has middleware or
    /// handlers for these errors; without them Rust answers alone.
    fallback: Option<usize>,
    /// false: the fallback is only for invalid input of a route with `guard`
    fallback_all: bool,
    /// the Salama object: `request.app`
    py_app: Py<PyAny>,
    /// the app that was started: `py_app`, unless this one is mounted in another
    root_app: Py<PyAny>,
    proxies: client::Proxies,
    /// `app.mount("/admin", admin_app)`, longest prefix first
    mounts: Vec<AppMount>,
    /// routes[..user_routes] are the app's own; after them come /docs and the like
    user_routes: usize,
}

impl App {
    /// An app without routes that serves nothing, for `Request(scope)`.
    fn empty(py_app: Py<PyAny>, root_app: Py<PyAny>) -> PyResult<App> {
        Ok(App {
            watch: stall::Watch::new(),
            routers: HashMap::new(),
            routes: Vec::new(),
            loops: Vec::new(),
            next_loop: std::sync::atomic::AtomicUsize::new(0),
            cors: None,
            guard: None,
            statics: Vec::new(),
            gzip: None,
            limits: Limits { max_body: 0, header_timeout: Duration::ZERO, body_timeout: Duration::ZERO, max_connections: 1 },
            fallback: None,
            fallback_all: false,
            py_app,
            root_app,
            proxies: client::Proxies::new(&[])?,
            mounts: Vec::new(),
            user_routes: 0,
        })
    }
}

struct AppMount {
    prefix: String,
    /// how many routes the app had when this was mounted: those go first, as in FastAPI
    after: usize,
    app: Arc<App>,
}

/// Where the app that handles the request is mounted ("/admin"), in the extensions of the request.
#[derive(Clone)]
struct Root(String);

fn root_of<B>(req: &Request<B>) -> &str {
    req.extensions().get::<Root>().map_or("", |r| r.0.as_str())
}

/// The mounted app that gets `path`, and the rest of the path. `route`: the route of `app` that matches too.
fn mount_of<'a, 'p>(app: &'a App, path: &'p str, route: Option<usize>) -> Option<(&'a AppMount, &'p str)> {
    app.mounts.iter().find_map(|m| {
        let rest = path.strip_prefix(m.prefix.as_str())?;
        let inside = rest.starts_with('/') || (rest.is_empty() && !m.prefix.is_empty());
        let route_first = route.is_some_and(|ix| ix < m.after || ix >= app.user_routes);
        (inside && !route_first).then_some((m, rest))
    })
}

/// Hand the request to a mounted app, which sees the path without the prefix.
fn handle_mounted(m: &AppMount, rest: &str, mut req: Request<Incoming>) -> std::pin::Pin<Box<dyn std::future::Future<Output = Result<Resp, Infallible>> + Send>> {
    let root = format!("{}{}", root_of(&req), m.prefix);
    let query = req.uri().query().map(|q| format!("?{q}")).unwrap_or_default();
    if rest.is_empty() {
        let mut r = respond(StatusCode::TEMPORARY_REDIRECT, "text/plain; charset=utf-8", Bytes::new());
        if let Ok(v) = HeaderValue::from_str(&format!("{root}/{query}")) {
            r.headers_mut().insert(hyper::header::LOCATION, v);
        }
        return Box::pin(std::future::ready(Ok(r)));
    }
    let Ok(pq) = hyper::http::uri::PathAndQuery::try_from(format!("{rest}{query}")) else {
        return Box::pin(std::future::ready(Ok(json_error(StatusCode::NOT_FOUND, "Not Found"))));
    };
    *req.uri_mut() = hyper::Uri::from(pq);
    req.extensions_mut().insert(Root(root));
    Box::pin(handle_top(m.app.clone(), req))
}

/// Request limits (`Salama(max_body_bytes=..., ...)`).
#[derive(Clone, Copy)]
struct Limits {
    max_body: usize,
    /// time to receive the request headers, and the whole body
    header_timeout: Duration,
    body_timeout: Duration,
    max_connections: usize,
}

type LimitsSpec = (usize, f64, f64, usize);

/// Most validation errors reported for one request (a huge invalid list must not use huge memory).
const MAX_VALIDATION_ERRORS: usize = 100;
/// Responses bigger than this are sent uncompressed (gzip runs on the request thread).
const GZIP_MAX: usize = 8 * 1024 * 1024;

// --------------------------------------------------------- response cache
//
// Routes with `cache=` keep their finished responses (after gzip, before CORS) here. A hit is
// answered entirely in Rust: no GIL, no Python. One cache per process (workers have their own).

struct CachedResp {
    status: StatusCode,
    headers: HeaderMap,
    body: Bytes,
    etag: HeaderValue,
    stored: std::time::Instant,
    expires: std::time::Instant,
}

impl CachedResp {
    fn size(&self, key: &str) -> usize {
        self.body.len() + key.len() + 256
    }
}

#[derive(Default)]
struct RespCacheInner {
    /// path -> (rest of the key: query, vary values, encoding) -> response
    paths: HashMap<String, HashMap<String, Arc<CachedResp>>>,
    entries: usize,
    bytes: usize,
}

struct RespCache {
    inner: std::sync::RwLock<RespCacheInner>,
    max_bytes: std::sync::atomic::AtomicUsize,
    entry_max: std::sync::atomic::AtomicUsize,
    hits: std::sync::atomic::AtomicU64,
    misses: std::sync::atomic::AtomicU64,
    /// Bumped by invalidate(path=) for that path's slot, and by invalidate(prefix=)/clear in `all_gen`.
    /// A miss stores its answer only if neither changed while the handler ran.
    path_gen: [std::sync::atomic::AtomicU64; GEN_SLOTS],
    all_gen: std::sync::atomic::AtomicU64,
}

static RESP_CACHE: std::sync::LazyLock<RespCache> = std::sync::LazyLock::new(|| RespCache {
    inner: std::sync::RwLock::new(RespCacheInner::default()),
    max_bytes: std::sync::atomic::AtomicUsize::new(64 * 1024 * 1024),
    entry_max: std::sync::atomic::AtomicUsize::new(1024 * 1024),
    hits: std::sync::atomic::AtomicU64::new(0),
    misses: std::sync::atomic::AtomicU64::new(0),
    path_gen: [const { std::sync::atomic::AtomicU64::new(0) }; GEN_SLOTS],
    all_gen: std::sync::atomic::AtomicU64::new(0),
});

const GEN_SLOTS: usize = 256;

fn gen_slot(path: &str) -> usize {
    use std::hash::{Hash, Hasher};
    let mut h = std::collections::hash_map::DefaultHasher::new();
    path.hash(&mut h);
    (h.finish() as usize) % GEN_SLOTS
}

impl RespCache {
    /// Generation seen by a miss on `path` (both counters packed: they only need to compare equal).
    fn generation(&self, path: &str) -> (u64, u64) {
        use std::sync::atomic::Ordering::Acquire;
        (self.path_gen[gen_slot(path)].load(Acquire), self.all_gen.load(Acquire))
    }
}

const RESP_CACHE_MAX_ENTRIES: usize = 10_000;

impl RespCache {
    fn get(&self, path: &str, rest: &str) -> Option<Arc<CachedResp>> {
        let hit = self.inner.read().unwrap().paths.get(path)?.get(rest).cloned()?;
        (hit.expires > std::time::Instant::now()).then_some(hit)
    }

    fn put(&self, path: &str, rest: String, entry: CachedResp) {
        use std::sync::atomic::Ordering::Relaxed;
        let size = entry.size(&rest) + path.len();
        let max = self.max_bytes.load(Relaxed);
        if entry.body.len() > self.entry_max.load(Relaxed) || size > max {
            return;
        }
        let mut c = self.inner.write().unwrap();
        if let Some(old) = c.paths.get_mut(path).and_then(|m| m.remove(&rest)) {
            c.entries -= 1;
            c.bytes -= old.size(&rest) + path.len();
        }
        if c.bytes + size > max || c.entries >= RESP_CACHE_MAX_ENTRIES {
            // make room for a tenth more at once, so a full cache does not sort on every miss
            c.evict(size + max / 10, max, RESP_CACHE_MAX_ENTRIES - RESP_CACHE_MAX_ENTRIES / 10);
        }
        c.paths.entry(path.to_owned()).or_default().insert(rest, Arc::new(entry));
        c.entries += 1;
        c.bytes += size;
    }

    fn remove_where(&self, exact: Option<&str>, mut f: impl FnMut(&str) -> bool) -> usize {
        match exact {
            Some(path) => self.path_gen[gen_slot(path)].fetch_add(1, std::sync::atomic::Ordering::AcqRel),
            None => self.all_gen.fetch_add(1, std::sync::atomic::Ordering::AcqRel),
        };
        let mut c = self.inner.write().unwrap();
        let gone: Vec<String> = c.paths.keys().filter(|p| f(p)).cloned().collect();
        let mut n = 0;
        for p in gone {
            if let Some(m) = c.paths.remove(&p) {
                n += m.len();
                c.entries -= m.len();
                c.bytes -= m.iter().map(|(k, e)| e.size(k) + p.len()).sum::<usize>();
            }
        }
        n
    }
}

impl RespCacheInner {
    /// Make room for `need` bytes: drop expired entries, then those that expire soonest.
    fn evict(&mut self, need: usize, max: usize, max_entries: usize) {
        let now = std::time::Instant::now();
        let mut all: Vec<(std::time::Instant, String, String, usize)> = Vec::with_capacity(self.entries);
        for (p, m) in &self.paths {
            for (k, e) in m {
                all.push((if e.expires <= now { now - Duration::from_secs(3600) } else { e.expires }, p.clone(), k.clone(), e.size(k) + p.len()));
            }
        }
        all.sort_by_key(|t| t.0);
        for (exp, p, k, size) in all {
            if self.bytes + need <= max && self.entries < max_entries && exp > now {
                break;
            }
            if let Some(m) = self.paths.get_mut(&p) {
                if m.remove(&k).is_some() {
                    self.entries -= 1;
                    self.bytes -= size;
                }
                if m.is_empty() {
                    self.paths.remove(&p);
                }
            }
        }
    }
}

fn body_etag(body: &Bytes) -> HeaderValue {
    use std::hash::{Hash, Hasher};
    let mut h = std::collections::hash_map::DefaultHasher::new();
    body.hash(&mut h);
    let a = h.finish();
    body.len().hash(&mut h);
    HeaderValue::from_str(&format!("\"{a:016x}{:08x}\"", h.finish() as u32)).unwrap()
}

fn etag_matches(if_none_match: &[HeaderValue], etag: &HeaderValue) -> bool {
    let Ok(tag) = etag.to_str() else { return false };
    if_none_match
        .iter()
        .filter_map(|v| v.to_str().ok())
        .flat_map(|v| v.split(','))
        .map(str::trim)
        .any(|t| t == "*" || t.trim_start_matches("W/") == tag)
}

/// The route's `cache=` time if this request may be answered from the cache.
/// Requests carrying credentials are not, unless the route varies on that header.
fn cache_route(app: &App, req: &Request<Incoming>) -> Option<usize> {
    if req.method() != Method::GET && req.method() != Method::HEAD {
        return None;
    }
    let m = app.routers.get(&Method::GET)?.at(req.uri().path()).ok()?;
    let ix = *m.value;
    let route = &app.routes[ix];
    route.cache_ttl?;
    if mount_of(app, req.uri().path(), Some(ix)).is_some() {
        return None;
    }
    let h = req.headers();
    for cred in [AUTHORIZATION, COOKIE, PROXY_AUTHORIZATION] {
        if h.contains_key(&cred) && !route.vary.contains(&cred) {
            return None;
        }
    }
    Some(ix)
}

fn no_store(h: &HeaderMap) -> bool {
    h.get_all(CACHE_CONTROL)
        .iter()
        .filter_map(|v| v.to_str().ok())
        .any(|v| v.split(',').any(|d| matches!(d.trim().to_ascii_lowercase().as_str(), "no-store" | "private")))
}

async fn handle_cached(app: Arc<App>, req: Request<Incoming>, gzip: bool, route_ix: usize) -> Resp {
    let route = &app.routes[route_ix];
    let ttl = route.cache_ttl.unwrap();
    let head = req.method() == Method::HEAD;
    // decoded, so /items/%31 and /items/1 share an entry and invalidate(path=) finds both
    let path = percent_decode(&format!("{}{}", root_of(&req), req.uri().path()));
    // rest of the key: sorted query, vary header values, encoding
    // the query as sent: reordering it could mix up `?id=1&id=2` and `?id=2&id=1`, which the
    // handler may read differently
    let mut rest = String::from(req.uri().query().unwrap_or(""));
    for name in &route.vary {
        rest.push('\n');
        for v in req.headers().get_all(name) {
            rest.push_str(&String::from_utf8_lossy(v.as_bytes()));
            rest.push('\x1f');
        }
    }
    rest.push_str(if gzip { "\ngzip" } else { "\nidentity" });
    let origin = req.headers().get(ORIGIN).and_then(|v| v.to_str().ok()).map(str::to_owned);
    let if_none_match: Vec<HeaderValue> = req.headers().get_all(IF_NONE_MATCH).iter().cloned().collect();
    let cache = &*RESP_CACHE;
    use std::sync::atomic::Ordering::Relaxed;

    let (mut resp, etag) = if let Some(hit) = cache.get(&path, &rest) {
        cache.hits.fetch_add(1, Relaxed);
        let mut r = Response::new(full(if head { Bytes::new() } else { hit.body.clone() }));
        *r.status_mut() = hit.status;
        *r.headers_mut() = hit.headers.clone();
        let h = r.headers_mut();
        h.insert("x-cache", HeaderValue::from_static("HIT"));
        h.insert(AGE, HeaderValue::from(hit.stored.elapsed().as_secs()));
        if head {
            h.insert(CONTENT_LENGTH, HeaderValue::from(hit.body.len()));
        }
        (r, Some(hit.etag.clone()))
    } else if head {
        // HEAD is only answered from a GET entry; otherwise the normal path handles it
        return match handle_with_cors(app.clone(), req).await {
            Ok(r) => r,
            Err(e) => match e {},
        };
    } else {
        cache.misses.fetch_add(1, Relaxed);
        // an invalidate() while the handler runs must not be undone by storing its (older) answer
        let generation = cache.generation(&path);
        let r = match handle(app.clone(), req).await {
            Ok(r) => r,
            Err(e) => match e {},
        };
        let r = match (&app.gzip, gzip) {
            (Some(g), true) => gzip_response(r, g).await,
            _ => r,
        };
        // streamed answers (no known length) are never cached: they may never end
        let streamed = hyper::body::Body::size_hint(r.body()).upper().is_none();
        if r.status() == StatusCode::OK && !streamed && !r.headers().contains_key(SET_COOKIE) && !no_store(r.headers()) {
            let (mut parts, body) = r.into_parts();
            let bytes = body.collect().await.map(|c| c.to_bytes()).unwrap_or_default();
            let etag = match parts.headers.get(ETAG) {
                Some(v) => v.clone(),
                None => {
                    let v = body_etag(&bytes);
                    parts.headers.insert(ETAG, v.clone());
                    v
                }
            };
            if !route.vary.is_empty() {
                for name in &route.vary {
                    if let Ok(v) = HeaderValue::from_str(name.as_str()) {
                        parts.headers.append(VARY, v);
                    }
                }
            }
            let now = std::time::Instant::now();
            if cache.generation(&path) == generation {
                cache.put(
                &path,
                rest,
                CachedResp {
                    status: parts.status,
                    headers: parts.headers.clone(),
                    body: bytes.clone(),
                    etag: etag.clone(),
                    stored: now,
                    expires: now + ttl,
                },
                );
            }
            parts.headers.insert("x-cache", HeaderValue::from_static("MISS"));
            (Response::from_parts(parts, full(bytes)), Some(etag))
        } else {
            (r, None)
        }
    };
    if let Some(etag) = etag {
        if etag_matches(&if_none_match, &etag) {
            let (mut parts, _) = resp.into_parts();
            parts.status = StatusCode::NOT_MODIFIED;
            parts.headers.remove(CONTENT_LENGTH);
            parts.headers.remove(CONTENT_TYPE);
            resp = Response::from_parts(parts, full(Bytes::new()));
        }
    }
    if let (Some(cors), Some(origin)) = (&app.cors, origin) {
        cors.decorate(&origin, &mut resp);
    }
    resp
}

/// cache_configure(max_bytes, entry_max_bytes): limits of this process's response cache
#[pyfunction]
fn cache_configure(max_bytes: usize, entry_max_bytes: usize) {
    use std::sync::atomic::Ordering::Relaxed;
    RESP_CACHE.max_bytes.store(max_bytes, Relaxed);
    RESP_CACHE.entry_max.store(entry_max_bytes, Relaxed);
}

/// cache_invalidate(path=None, prefix=None) -> number of entries removed (this process only)
#[pyfunction]
#[pyo3(signature = (path = None, prefix = None))]
fn cache_invalidate(py: Python<'_>, path: Option<String>, prefix: Option<String>) -> usize {
    py.detach(|| match (path, prefix) {
        (None, None) => RESP_CACHE.remove_where(None, |_| true),
        (Some(path), None) => RESP_CACHE.remove_where(Some(&path), |p| p == path),
        (path, prefix) => RESP_CACHE.remove_where(None, |p| {
            path.as_deref().is_some_and(|x| x == p) || prefix.as_deref().is_some_and(|x| p.starts_with(x))
        }),
    })
}

/// cache_stats() -> (hits, misses, entries, bytes)
#[pyfunction]
fn cache_stats() -> (u64, u64, usize, usize) {
    use std::sync::atomic::Ordering::Relaxed;
    let c = RESP_CACHE.inner.read().unwrap();
    (RESP_CACHE.hits.load(Relaxed), RESP_CACHE.misses.load(Relaxed), c.entries, c.bytes)
}

/// `app.mount_static(prefix, directory)`: files served from Rust when no route matches.
struct StaticMount {
    /// a missing file gets the 404.html of the folder, if there is one (`StaticFiles(html=True)`)
    not_found: bool,
    prefix: String,
    dir: std::path::PathBuf,
    /// canonical form of `dir`, computed once (None: folder missing)
    root: Option<std::path::PathBuf>,
    index: String,
    /// app.frontend(): "auto", "index.html", "404.html" or "" (nothing) for a missing file; None: a plain folder
    frontend: Option<String>,
    /// request path -> file, like nginx's open_file_cache: re-checked on disk at most once a second
    cache: std::sync::RwLock<HashMap<String, Arc<CachedFile>>>,
}

struct CachedFile {
    path: std::path::PathBuf,
    len: u64,
    mtime: Option<std::time::SystemTime>,
    etag: String,
    last_modified: Option<HeaderValue>,
    content_type: &'static str,
    /// contents for files up to STATIC_CACHE_MAX bytes; bigger files are read per request
    body: Option<Bytes>,
    checked: std::time::Instant,
}

const STATIC_CACHE_MAX: u64 = 2 * 1024 * 1024;
/// contents kept in memory per mount, in total; past it files are read from disk per request
const STATIC_CACHE_TOTAL: u64 = 64 * 1024 * 1024;
const STATIC_RECHECK: std::time::Duration = std::time::Duration::from_secs(1);

impl StaticMount {
    /// The file for a cleaned relative path, from the cache or the disk.
    fn lookup(&self, key: &str, clean: &std::path::Path) -> Option<Arc<CachedFile>> {
        let cached = self.cache.read().unwrap().get(key).cloned();
        if let Some(c) = &cached {
            if c.checked.elapsed() < STATIC_RECHECK {
                return cached;
            }
        }
        // a frontend may be built after the app started
        let late = if self.root.is_none() { std::fs::canonicalize(&self.dir).ok() } else { None };
        let root = self.root.as_ref().or(late.as_ref())?;
        let mut file = self.dir.join(clean);
        let meta = match std::fs::metadata(&file) {
            Ok(md) if md.is_dir() => {
                file = file.join(&self.index);
                std::fs::metadata(&file).ok().filter(|m| m.is_file())?
            }
            Ok(md) if md.is_file() => md,
            _ => {
                if cached.is_some() {
                    self.cache.write().unwrap().remove(key);
                }
                return None;
            }
        };
        let mtime = meta.modified().ok();
        if let Some(c) = &cached {
            if c.len == meta.len() && c.mtime == mtime && c.path == file {
                let fresh = Arc::new(CachedFile { checked: std::time::Instant::now(), ..clone_entry(c) });
                self.cache.write().unwrap().insert(key.to_owned(), fresh.clone());
                return Some(fresh);
            }
        }
        // A symlink inside the folder must not lead outside it.
        let real = std::fs::canonicalize(&file).ok()?;
        if !real.starts_with(root) {
            return None;
        }
        let nanos = mtime.and_then(|t| t.duration_since(UNIX_EPOCH).ok()).map(|d| d.as_nanos()).unwrap_or(0);
        let used: u64 = {
            let cache = self.cache.read().unwrap();
            cache.iter().filter(|(k, _)| k.as_str() != key).filter_map(|(_, c)| c.body.as_ref()).map(|b| b.len() as u64).sum()
        };
        let body = if meta.len() <= STATIC_CACHE_MAX && used + meta.len() <= STATIC_CACHE_TOTAL {
            std::fs::read(&file).ok().map(Bytes::from)
        } else {
            None
        };
        let entry = Arc::new(CachedFile {
            content_type: content_type_for(&file),
            path: file,
            len: meta.len(),
            mtime,
            etag: format!("\"{:x}-{:x}\"", meta.len(), nanos),
            last_modified: mtime.and_then(|t| HeaderValue::from_str(&httpdate::fmt_http_date(t)).ok()),
            body,
            checked: std::time::Instant::now(),
        });
        let mut cache = self.cache.write().unwrap();
        if cache.len() > 10_000 {
            cache.clear();
        }
        cache.insert(key.to_owned(), entry.clone());
        Some(entry)
    }
}

fn clone_entry(c: &CachedFile) -> CachedFile {
    CachedFile {
        path: c.path.clone(),
        len: c.len,
        mtime: c.mtime,
        etag: c.etag.clone(),
        last_modified: c.last_modified.clone(),
        content_type: c.content_type,
        body: c.body.clone(),
        checked: c.checked,
    }
}

/// `app.add_gzip(minimum_size, compresslevel)`
struct Gzip {
    min_size: usize,
    level: u32,
}

/// CORS handled natively: preflight requests never reach Python.
struct Cors {
    origins: Vec<String>,
    any_origin: bool,
    methods: HeaderValue,
    headers: Option<HeaderValue>, // None = echo the requested headers ("*")
    credentials: bool,
    max_age: HeaderValue,
    expose: Option<HeaderValue>,
}

impl Cors {
    fn allowed(&self, origin: &str) -> bool {
        self.any_origin || self.origins.iter().any(|o| o == origin)
    }

    fn allow_origin_value(&self, origin: &str) -> HeaderValue {
        if self.any_origin && !self.credentials {
            HeaderValue::from_static("*")
        } else {
            HeaderValue::from_str(origin).unwrap_or(HeaderValue::from_static("null"))
        }
    }

    fn preflight(&self, origin: &str, req_headers: Option<&HeaderValue>) -> Resp {
        if !self.allowed(origin) {
            return respond(StatusCode::BAD_REQUEST, "text/plain; charset=utf-8", "Disallowed CORS origin");
        }
        let mut r = respond(StatusCode::OK, "text/plain; charset=utf-8", "OK");
        let h = r.headers_mut();
        h.insert("access-control-allow-origin", self.allow_origin_value(origin));
        h.insert("access-control-allow-methods", self.methods.clone());
        match (&self.headers, req_headers) {
            (Some(v), _) => {
                h.insert("access-control-allow-headers", v.clone());
            }
            (None, Some(v)) => {
                h.insert("access-control-allow-headers", v.clone());
            }
            _ => {}
        }
        h.insert("access-control-max-age", self.max_age.clone());
        if self.credentials {
            h.insert("access-control-allow-credentials", HeaderValue::from_static("true"));
        }
        if !(self.any_origin && !self.credentials) {
            h.insert(VARY, HeaderValue::from_static("Origin"));
        }
        r
    }

    fn decorate(&self, origin: &str, r: &mut Resp) {
        if !self.allowed(origin) {
            return;
        }
        let h = r.headers_mut();
        h.insert("access-control-allow-origin", self.allow_origin_value(origin));
        if self.credentials {
            h.insert("access-control-allow-credentials", HeaderValue::from_static("true"));
        }
        if let Some(v) = &self.expose {
            h.insert("access-control-expose-headers", v.clone());
        }
        if !(self.any_origin && !self.credentials) {
            h.append(VARY, HeaderValue::from_static("Origin"));
        }
    }
}

fn parse_kind(spec: &Bound<'_, PyAny>) -> PyResult<Kind> {
    // spec is either a str ("int", "str", ...) or a tuple ("list", inner) / ("model", fields, factory)
    if let Ok(s) = spec.cast::<PyString>() {
        return Ok(match s.to_str()? {
            "int" => Kind::Int,
            "float" => Kind::Float,
            "str" => Kind::Str,
            "bool" => Kind::Bool,
            "any" => Kind::Any,
            "dict" => Kind::Dict,
            "bytes" => Kind::Bytes,
            other => return Err(PyValueError::new_err(format!("unknown kind {other}"))),
        });
    }
    let t = spec.cast::<PyTuple>()?;
    let tag: String = t.get_item(0)?.extract()?;
    match tag.as_str() {
        "optional" => Ok(Kind::Optional(Box::new(parse_kind(&t.get_item(1)?)?))),
        "list" => Ok(Kind::List(Box::new(parse_kind(&t.get_item(1)?)?))),
        "upload" => Ok(Kind::Upload(Arc::new(t.get_item(1)?.unbind()))),
        "form_any" => Ok(Kind::FormAny(Arc::new(t.get_item(1)?.unbind()))),
        "form_all" => Ok(Kind::FormAll(Arc::new(t.get_item(1)?.unbind()))),
        "model" => {
            let mut fields = Vec::new();
            for f in t.get_item(1)?.cast::<PyList>()?.iter() {
                let ft = f.cast::<PyTuple>()?;
                fields.push(Field {
                    name: ft.get_item(0)?.extract()?,
                    kind: parse_kind(&ft.get_item(1)?)?,
                    required: ft.get_item(2)?.extract()?,
                });
            }
            let factory = t.get_item(2)?;
            let factory = if factory.is_none() { None } else { Some(factory.unbind()) };
            let parse = if t.len() > 3 && !t.get_item(3)?.is_none() { Some(t.get_item(3)?.unbind()) } else { None };
            Ok(Kind::Model(Arc::new(Model { fields, factory, parse })))
        }
        "iso" => Ok(Kind::Iso(Arc::new(IsoKind {
            date_only: t.get_item(1)?.extract::<String>()? == "date",
            factory: t.get_item(2)?.unbind(),
        }))),
        "choice" => {
            let mut values = Vec::new();
            for v in t.get_item(1)?.cast::<PyList>()?.iter() {
                values.push(py_to_json(&v)?);
            }
            let factory = t.get_item(2)?;
            let factory = if factory.is_none() { None } else { Some(factory.unbind()) };
            Ok(Kind::Choice(Arc::new(ChoiceKind { values, factory })))
        }
        "constrained" => {
            let inner = parse_kind(&t.get_item(1)?)?;
            let d = t.get_item(2)?;
            let d = d.cast::<PyDict>()?;
            let num = |k: &str| -> PyResult<Option<f64>> {
                match d.get_item(k)? {
                    Some(v) if !v.is_none() => Ok(Some(v.extract()?)),
                    _ => Ok(None),
                }
            };
            let len = |k: &str| -> PyResult<Option<usize>> {
                match d.get_item(k)? {
                    Some(v) if !v.is_none() => Ok(Some(v.extract()?)),
                    _ => Ok(None),
                }
            };
            Ok(Kind::Constrained(
                Box::new(inner),
                Arc::new(Constraints {
                    ge: num("ge")?,
                    gt: num("gt")?,
                    le: num("le")?,
                    lt: num("lt")?,
                    min_len: len("min_length")?,
                    max_len: len("max_length")?,
                }),
            ))
        }
        other => Err(PyValueError::new_err(format!("unknown kind {other}"))),
    }
}

/// A plain Python value (str/int/float/bool/None) as JSON, for Literal/Enum values.
fn py_to_json(v: &Bound<'_, PyAny>) -> PyResult<Value> {
    if v.is_none() {
        Ok(Value::Null)
    } else if let Ok(b) = v.cast::<PyBool>() {
        Ok(Value::Bool(b.is_true()))
    } else if let Ok(i) = v.cast::<PyInt>() {
        Ok(Value::from(i.extract::<i64>()?))
    } else if let Ok(f) = v.cast::<PyFloat>() {
        Ok(serde_json::Number::from_f64(f.value()).map(Value::Number).unwrap_or(Value::Null))
    } else {
        Ok(Value::String(v.str()?.to_str()?.to_owned()))
    }
}

/// prefix, folder, index file, and for app.frontend() what to send for a missing file
type StaticSpec = (String, String, String, Option<String>, bool);
type GzipSpec = (usize, u32);

/// allowed hosts, www redirect, https only
type GuardSpec = (Option<Vec<String>>, bool, bool);

type CorsSpec = (Vec<String>, Vec<String>, Vec<String>, bool, u32, Vec<String>);

fn build_app(
    watch: &Arc<stall::Watch>,
    routes: &Bound<'_, PyList>,
    loops: Vec<Py<LoopQueue>>,
    cors: Option<CorsSpec>,
    statics: Vec<StaticSpec>,
    gzip: Option<GzipSpec>,
    limits: LimitsSpec,
    py_app: Py<PyAny>,
    root_app: Py<PyAny>,
    trusted_proxies: Vec<String>,
    user_routes: usize,
    mounts: &Bound<'_, PyList>,
    guard: GuardSpec,
) -> PyResult<App> {
    let py = routes.py();
    let mut inner = Vec::new();
    for m in mounts.iter() {
        // (prefix, after, routes, app, cors, statics, gzip, limits, user_routes, mounts, guard)
        let t = m.cast::<PyTuple>()?;
        let sub = build_app(
            watch,
            t.get_item(2)?.cast::<PyList>()?,
            loops.iter().map(|l| l.clone_ref(py)).collect(),
            t.get_item(4)?.extract()?,
            t.get_item(5)?.extract()?,
            t.get_item(6)?.extract()?,
            t.get_item(7)?.extract()?,
            t.get_item(3)?.unbind(),
            root_app.clone_ref(py),
            trusted_proxies.clone(),
            t.get_item(8)?.extract()?,
            t.get_item(9)?.cast::<PyList>()?,
            t.get_item(10)?.extract()?,
        )?;
        inner.push(AppMount { prefix: t.get_item(0)?.extract()?, after: t.get_item(1)?.extract()?, app: Arc::new(sub) });
    }
    inner.sort_by_key(|m| std::cmp::Reverse(m.prefix.len()));
    if let Some((origins, _, _, true, ..)) = &cors {
        if origins.iter().any(|o| o == "*") {
            return Err(PyValueError::new_err(
                "CORS: allow_origins=['*'] with allow_credentials=True would let any website read \
                 logged-in responses; list the allowed origins instead",
            ));
        }
    }
    let secs = |v: f64, name: &str| {
        if v.is_finite() && v > 0.0 {
            Ok(Duration::from_secs_f64(v))
        } else {
            Err(PyValueError::new_err(format!("{name} must be a number of seconds > 0")))
        }
    };
    let limits = Limits {
        max_body: limits.0,
        header_timeout: secs(limits.1, "header_timeout")?,
        body_timeout: secs(limits.2, "body_timeout")?,
        max_connections: limits.3.max(1),
    };
    let cors = match cors {
        None => None,
        Some((origins, methods, headers, credentials, max_age, expose)) => {
            let hv = |v: String| HeaderValue::from_str(&v).map_err(|e| PyValueError::new_err(e.to_string()));
            Some(Cors {
                any_origin: origins.iter().any(|o| o == "*"),
                origins,
                methods: hv(methods.join(", "))?,
                headers: if headers.iter().any(|h| h == "*") { None } else { Some(hv(headers.join(", "))?) },
                credentials,
                max_age: hv(max_age.to_string())?,
                expose: if expose.is_empty() { None } else { Some(hv(expose.join(", "))?) },
            })
        }
    };
    let mut app = App {
        watch: watch.clone(),
        routers: HashMap::new(),
        routes: Vec::new(),
        loops,
        next_loop: std::sync::atomic::AtomicUsize::new(0),
        cors,
        statics: statics
            .into_iter()
            .map(|(prefix, dir, index, frontend, not_found)| {
                let dir = std::path::PathBuf::from(dir);
                let root = std::fs::canonicalize(&dir).ok();
                StaticMount { prefix, dir, root, index, frontend, not_found, cache: std::sync::RwLock::new(HashMap::new()) }
            })
            .collect(),
        gzip: gzip.map(|(min_size, level)| Gzip { min_size, level: level.min(9) }),
        limits,
        fallback: None,
        fallback_all: false,
        py_app,
        root_app,
        proxies: client::Proxies::new(&trusted_proxies)?,
        guard: (guard.0.is_some() || guard.2).then_some(Guard { hosts: guard.0, www: guard.1, https: guard.2 }),
        mounts: inner,
        user_routes,
    };
    for r in routes.iter() {
        // (method, path, handler, [(name, source, kind, required, default), ...], is_async)
        let t = r.cast::<PyTuple>()?;
        let method: String = t.get_item(0)?.extract()?;
        let path: String = t.get_item(1)?.extract()?;
        let handler = t.get_item(2)?.unbind();
        let mut params = Vec::new();
        for p in t.get_item(3)?.cast::<PyList>()?.iter() {
            let pt = p.cast::<PyTuple>()?;
            let source = match pt.get_item(1)?.extract::<String>()?.as_str() {
                "path" => Source::Path,
                "query" => Source::Query,
                "header" => Source::Header,
                "cookie" => Source::Cookie,
                "body" => Source::Body,
                "form" => Source::Form,
                "request" => Source::Request,
                other => return Err(PyValueError::new_err(format!("unknown source {other}"))),
            };
            let default = pt.get_item(4)?;
            let name: String = pt.get_item(0)?.extract()?;
            // optional: (.., name in the request, embed)
            let wire: String = if pt.len() > 5 { pt.get_item(5)?.extract()? } else { name.clone() };
            params.push(Param {
                name,
                header_key: wire.to_ascii_lowercase().replace('-', "_"),
                wire,
                embed: pt.len() > 6 && pt.get_item(6)?.extract()?,
                shared: false,
                source,
                kind: parse_kind(&pt.get_item(2)?)?,
                required: pt.get_item(3)?.extract()?,
                default: if default.is_none() { None } else { Some(default.unbind()) },
            });
        }
        for i in 0..params.len() {
            let p = &params[i];
            let shared = p.source == Source::Body && params[i + 1..].iter().any(|q| q.source == Source::Body && q.wire == p.wire);
            params[i].shared = shared;
        }
        let has = |s: Source| params.iter().any(|p| p.source == s);
        let is_async: bool = t.get_item(4)?.extract()?;
        // optional: (.., cache seconds (0 = none), [vary header names])
        let cache_secs: f64 = if t.len() > 5 { t.get_item(5)?.extract()? } else { 0.0 };
        let cache_ttl = (cache_secs > 0.0 && method == "GET").then(|| Duration::from_secs_f64(cache_secs));
        let vary_names: Vec<String> = if t.len() > 6 { t.get_item(6)?.extract()? } else { Vec::new() };
        // optional: (.., websocket settings)
        let ws_cfg = if t.len() > 7 && !t.get_item(7)?.is_none() {
            Some(ws::cfg_from_spec(t.get_item(7)?.extract()?)?)
        } else {
            None
        };
        let vary = vary_names
            .iter()
            .map(|n| HeaderName::from_bytes(n.to_ascii_lowercase().as_bytes()).map_err(|e| PyValueError::new_err(format!("vary {n:?}: {e}"))))
            .collect::<PyResult<Vec<_>>>()?;
        if is_async && app.loops.is_empty() {
            return Err(PyValueError::new_err("async handler registered but no event loops given"));
        }
        let bodies: Vec<usize> = (0..params.len()).filter(|i| params[*i].source == Source::Body).collect();
        let parse_body = match bodies[..] {
            [i] if !params[i].embed && matches!(&params[i].kind, Kind::Model(m) if m.parse.is_some()) => Some(i),
            _ => None,
        };
        let names: Vec<_> = params.iter().map(|p: &Param| PyString::intern(py, &p.name)).collect();
        let kwnames = PyTuple::new(py, names)?.unbind();
        let route = Route {
            guard: t.len() > 8 && t.get_item(8)?.extract()?,
            cost: stall::Cost::new(),
            kwnames,
            path: path.clone(),
            is_async,
            needs_query: has(Source::Query),
            needs_query_multi: params.iter().any(|p| p.source == Source::Query && is_list(&p.kind)),
            needs_body: has(Source::Body),
            parse_body,
            needs_form: has(Source::Form),
            needs_headers: has(Source::Header) || has(Source::Cookie),
            needs_request: has(Source::Request),
            cache_ttl,
            vary,
            ws: ws_cfg,
            handler,
            params,
        };
        if method == "FALLBACK" || method == "GUARD" {
            app.fallback_all = method == "FALLBACK";
            app.fallback = Some(app.routes.len());
            app.routes.push(route);
            continue;
        }
        let m = Method::from_bytes(method.as_bytes())
            .map_err(|e| PyValueError::new_err(e.to_string()))?;
        app.routers
            .entry(m)
            .or_default()
            .insert(path.clone(), app.routes.len())
            .map_err(|e| PyValueError::new_err(format!("{path}: {e}")))?;
        app.routes.push(route);
    }
    Ok(app)
}

// ------------------------------------------------------- validation (no GIL)

/// A param value after validation, still in Rust.
enum Val {
    /// the request body, for pydantic to parse once the GIL is held (see `parse_raw`)
    Raw(Bytes),
    /// what pydantic made of it
    Py(Py<PyAny>),
    Json(Value),
    /// form fields that are files (or go to pydantic as they are)
    Part(form::Part),
    Parts(Vec<form::Part>),
    Form(Arc<form::Form>),
    Request,
    Missing,
    /// did not pass its checks
    Invalid,
}

/// Everything about the request a `salama.Request` object can expose.
#[derive(Clone)]
struct ReqData {
    method: String,
    path: String,
    query: String,
    headers: Vec<(String, String)>,
    path_params: Vec<(String, String)>,
    body: Bytes,
    ws: Option<Arc<ws::WsShared>>,
    app: Arc<App>,
    peer: SocketAddr,
    /// where `app` is mounted; `path` starts with it
    root: String,
    /// why the fallback route got this request
    problem: Option<Problem>,
    /// the path of the route whose input was wrong
    missed: Option<String>,
    /// that route and its arguments, `Val::Invalid` for the wrong ones
    refused: Option<(usize, Arc<std::sync::Mutex<Vec<Val>>>)>,
}

#[derive(Clone)]
enum Problem {
    /// 404, or 405 with the methods that would work
    NoRoute(Option<String>),
    /// the errors of a 422
    Invalid(Value),
}

/// One object per request, whatever the number of parameters that ask for it: they share `state`.
#[pyclass(frozen, name = "Request", module = "salama")]
struct PyRequest {
    d: Arc<ReqData>,
    state: pyo3::sync::PyOnceLock<Py<PyAny>>,
    /// the sessions read so far, by app
    sessions: pyo3::sync::PyOnceLock<Py<PyDict>>,
    /// `request.app` while middleware of an outer app runs
    outer: std::sync::Mutex<Option<Py<PyAny>>>,
    /// the ASGI scope, once somebody asked for it; ASGI middleware may change it
    scope: std::sync::Mutex<Option<Py<PyAny>>>,
    /// made in Python from a scope, not by the server
    alone: bool,
}

impl PyRequest {
    fn make_url(&self, py: Python<'_>, path: &str, query: &str) -> PyResult<Py<PyAny>> {
        if let Some(s) = self.changed(py) {
            let scheme: String = s.bind(py).call_method1("get", ("scheme", "http"))?.extract()?;
            let host = match self.header("host") {
                None if self.alone => s.bind(py).py().import("salama._asgi")?.call_method1("server_of", (s,))?.extract::<Option<String>>()?,
                h => h.map(str::to_owned),
            };
            return self.d.app.root_app.call_method1(py, "_url", (scheme, host, path, query));
        }
        let scheme = match (self.d.ws.is_some(), self.d.app.proxies.secure(self.d.peer, &self.d.headers)) {
            (false, false) => "http",
            (false, true) => "https",
            (true, false) => "ws",
            (true, true) => "wss",
        };
        self.d.app.root_app.call_method1(py, "_url", (scheme, self.header("host"), path, query))
    }

    fn new(d: Arc<ReqData>) -> PyRequest {
        PyRequest { d, state: pyo3::sync::PyOnceLock::new(), sessions: pyo3::sync::PyOnceLock::new(), outer: std::sync::Mutex::new(None), scope: std::sync::Mutex::new(None), alone: false }
    }

    fn changed(&self, py: Python<'_>) -> Option<Py<PyAny>> {
        self.scope.lock().unwrap().as_ref().map(|s| s.clone_ref(py))
    }

    fn header(&self, name: &str) -> Option<&str> {
        self.d.headers.iter().find(|(k, _)| k == name).map(|(_, v)| v.as_str())
    }
}

#[pymethods]
impl PyRequest {
    /// `Request(scope)`, as in Starlette: for tests and for code that has only an ASGI scope. It has no body.
    #[new]
    #[pyo3(signature = (scope, receive=None, send=None))]
    #[allow(clippy::type_complexity)]
    fn from_scope(scope: Bound<'_, PyDict>, receive: Option<Py<PyAny>>, send: Option<Py<PyAny>>) -> PyResult<PyRequest> {
        let _ = (receive, send);
        let py = scope.py();
        let asgi = py.import("salama._asgi")?;
        let (app, root_app, method, path, query, headers, path_params, root): (
            Py<PyAny>, Py<PyAny>, String, String, String, Vec<(String, String)>, Vec<(String, String)>, String,
        ) = asgi.call_method1("scope_parts", (&scope,))?.extract()?;
        let state = asgi.call_method1("scope_state", (&scope,))?.unbind();
        let d = ReqData {
            method,
            path,
            query,
            headers,
            path_params,
            body: Bytes::new(),
            ws: None,
            app: Arc::new(App::empty(app, root_app)?),
            peer: SocketAddr::from(([0, 0, 0, 0], 0)),
            root,
            problem: None,
            missed: None,
            refused: None,
        };
        let r = PyRequest { alone: true, ..PyRequest::new(Arc::new(d)) };
        let _ = r.state.set(py, state);
        r._set_scope(scope.into_any().unbind());
        Ok(r)
    }

    /// the WebSocket of a websocket route (used by salama.WebSocket)
    fn _ws(&self) -> PyResult<ws::WsConn> {
        match &self.d.ws {
            Some(sh) => Ok(ws::WsConn { sh: sh.clone() }),
            None => Err(PyRuntimeError::new_err("not a WebSocket request")),
        }
    }

    /// `state` may refer to the request again
    fn __traverse__(&self, visit: pyo3::PyVisit<'_>) -> Result<(), pyo3::PyTraverseError> {
        // SAFETY of `get` here: no Python code runs, it only reads the cell
        let py = unsafe { Python::assume_attached() };
        if let Some(s) = self.sessions.get(py) {
            visit.call(s)?;
        }
        if let Ok(g) = self.scope.try_lock() {
            if let Some(s) = g.as_ref() {
                visit.call(s)?;
            }
        }
        match self.state.get(py) {
            Some(s) => visit.call(s),
            None => Ok(()),
        }
    }

    /// The Salama app.
    #[getter]
    fn app(&self, py: Python<'_>) -> Py<PyAny> {
        self.outer.lock().unwrap().as_ref().unwrap_or(&self.d.app.py_app).clone_ref(py)
    }
    fn _set_app(&self, app: Option<Py<PyAny>>) {
        let old = std::mem::replace(&mut *self.outer.lock().unwrap(), app);
        drop(old); // after the lock
    }
    /// The ASGI scope, as in Starlette: a dict. Made when first asked for.
    #[getter]
    fn scope(slf: &Bound<'_, Self>) -> PyResult<Py<PyAny>> {
        let py = slf.py();
        if let Some(s) = slf.get().changed(py) {
            return Ok(s);
        }
        let made = slf.get().d.app.root_app.call_method1(py, "_make_scope", (slf,))?;
        slf.get()._set_scope(made.clone_ref(py));
        Ok(made)
    }
    fn _set_scope(&self, scope: Py<PyAny>) {
        let old = self.scope.lock().unwrap().replace(scope);
        drop(old); // after the lock
    }
    /// For the fallback route after a 422: the path of the route.
    #[getter]
    fn _missed(&self) -> Option<&str> {
        self.d.missed.as_deref()
    }
    /// For the fallback route after a 422: {name: argument} of the route, `_INVALID` for the wrong ones.
    fn _values<'py>(slf: &Bound<'py, Self>) -> PyResult<Bound<'py, PyDict>> {
        let py = slf.py();
        let out = PyDict::new(py);
        let d = &slf.get().d;
        if let Some((ix, values)) = &d.refused {
            let route = &d.app.routes[*ix];
            let values = std::mem::take(&mut *values.lock().unwrap());
            for (p, v) in route.params.iter().zip(build_args_for(py, route, &values, Some(d), Some(slf.clone().unbind()))?) {
                out.set_item(&p.name, v)?;
            }
        }
        Ok(out)
    }
    /// the scope if there is one already
    #[getter]
    fn _scope(&self, py: Python<'_>) -> Option<Py<PyAny>> {
        self.changed(py)
    }
    /// What an authentication middleware put in the scope.
    #[getter]
    fn user(slf: &Bound<'_, Self>) -> PyResult<Py<PyAny>> {
        slf.get().d.app.root_app.call_method1(slf.py(), "_from_scope", (slf, "user"))
    }
    #[getter]
    fn auth(slf: &Bound<'_, Self>) -> PyResult<Py<PyAny>> {
        slf.get().d.app.root_app.call_method1(slf.py(), "_from_scope", (slf, "auth"))
    }
    /// [(name, value)] as bytes, for the scope
    fn _raw_headers<'py>(&self, py: Python<'py>) -> Vec<(Bound<'py, PyBytes>, Bound<'py, PyBytes>)> {
        self.d.headers.iter().map(|(k, v)| (PyBytes::new(py, k.as_bytes()), PyBytes::new(py, v.as_bytes()))).collect()
    }
    /// Where the app of the route is mounted: "/admin", or "".
    #[getter]
    fn root_path(&self) -> &str {
        &self.d.root
    }
    /// Anything you want to keep during this request; starts with what the lifespan yielded.
    #[getter]
    fn state(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        self.state.get_or_try_init(py, || self.d.app.root_app.call_method0(py, "_request_state")).map(|s| s.clone_ref(py))
    }
    #[getter]
    fn _sessions(&self, py: Python<'_>) -> Py<PyDict> {
        self.sessions.get_or_init(py, || PyDict::new(py).unbind()).clone_ref(py)
    }
    /// A dict kept in a signed cookie (needs SessionMiddleware).
    #[getter]
    fn session(slf: &Bound<'_, Self>) -> PyResult<Py<PyAny>> {
        let py = slf.py();
        slf.get().d.app.root_app.call_method1(py, "_session_of", (slf,))
    }
    /// The address of the client: `.host`, `.port`.
    #[getter]
    fn client(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        if let Some(s) = self.changed(py) {
            let c = s.bind(py).call_method1("get", ("client",))?;
            return if c.is_none() { Ok(py.None()) } else { self.d.app.py_app.call_method1(py, "_address", (c.get_item(0)?, c.get_item(1)?)) };
        }
        let (host, port) = self.d.app.proxies.client(self.d.peer, &self.d.headers);
        self.d.app.py_app.call_method1(py, "_address", (host, port))
    }
    /// The whole URL, as `salama.datastructures.URL`.
    #[getter]
    fn url(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        self.make_url(py, &self.d.path, &self.d.query)
    }
    /// `http://host/`
    #[getter]
    fn base_url(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        self.make_url(py, "/", "")
    }
    /// The URL of a route: `request.url_for("item", item_id=5)`; the name is that of the function, or `name=`.
    #[pyo3(signature = (name, /, **path_params))]
    fn url_for(&self, py: Python<'_>, name: &str, path_params: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
        let own = (&self.d.app.py_app, &self.d.root);
        self.d.app.root_app.call_method1(py, "_url_for", (self.base_url(py)?, name, path_params, own.0, own.1))
    }

    /// For the fallback route: None (not found), the allowed methods (a 405) or the list of errors (a 422).
    fn _problem(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        Ok(match &self.d.problem {
            Some(Problem::NoRoute(Some(allow))) => PyString::new(py, allow).into_any().unbind(),
            Some(Problem::Invalid(errors)) => json_to_py(py, errors)?.unbind(),
            _ => py.None(),
        })
    }

    #[getter]
    fn method(&self) -> &str {
        &self.d.method
    }
    #[getter]
    fn path(&self) -> &str {
        &self.d.path
    }
    #[getter]
    fn query_string(&self) -> &str {
        &self.d.query
    }
    /// A dict; upper and lower case do not matter in the names.
    #[getter]
    fn headers<'py>(&self, py: Python<'py>) -> PyResult<Py<PyAny>> {
        if let Some(s) = self.changed(py) {
            return self.d.app.root_app.call_method1(py, "_scope_headers", (s,));
        }
        let d = PyDict::new(py);
        for (k, v) in &self.d.headers {
            d.set_item(k, v)?;
        }
        self.d.app.py_app.call_method1(py, "_headers", (d,))
    }
    /// A dict (the last value of each name), with `getlist(name)`.
    #[getter]
    fn query_params(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        self.d.app.py_app.call_method1(py, "_query_params", (&self.d.query,))
    }
    #[getter]
    fn path_params<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let d = PyDict::new(py);
        for (k, v) in &self.d.path_params {
            d.set_item(k, v)?;
        }
        Ok(d)
    }
    #[getter]
    /// bytes; `await request.body()`, as in FastAPI, works too.
    fn body(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        self.d.app.py_app.call_method1(py, "_body", (PyBytes::new(py, &self.d.body),))
    }
    /// `async for chunk in request.stream()`: the body, which is already here, in one chunk.
    fn stream(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        self.d.app.py_app.call_method1(py, "_body_stream", (PyBytes::new(py, &self.d.body),))
    }
    #[getter]
    fn cookies<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let d = PyDict::new(py);
        if self.changed(py).is_some() {
            let v = self.headers(py)?.bind(py).call_method1("get", ("cookie", ""))?.extract::<String>()?;
            for (name, value) in cookie_pairs(&v) {
                d.set_item(name, value)?;
            }
            return Ok(d);
        }
        for (_, v) in self.d.headers.iter().filter(|(k, _)| k == "cookie") {
            for (name, value) in cookie_pairs(v) {
                d.set_item(name, value)?;
            }
        }
        Ok(d)
    }
    /// Parse the body as JSON (in Rust). `await request.json()`, as in FastAPI, works too.
    fn json(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        match serde_json::from_slice::<Value>(&self.d.body) {
            Ok(v) => self.d.app.py_app.call_method1(py, "_json", (json_to_py(py, &v)?,)),
            Err(e) => {
                let text = String::from_utf8_lossy(&self.d.body);
                let at = json_error_at(&self.d.body, &e);
                let err = py.import("json")?.getattr("JSONDecodeError")?.call1((e.to_string(), text, at))?;
                Err(PyErr::from_value(err))
            }
        }
    }
    /// The fields of a form body (empty for any other content type), as `salama.FormData`.
    fn form<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let ctype = self.header("content-type").unwrap_or("");
        let salama = py.import("salama")?;
        match form::parse(ctype, &self.d.body) {
            Ok(f) => salama.getattr("FormData")?.call1((form::all_to_py(py, &salama.getattr("UploadFile")?.getattr("_part")?, &f)?,)),
            Err(msg) => Err(PyErr::from_value(salama.getattr("HTTPException")?.call1((400, msg))?)),
        }
    }
    fn __repr__(&self) -> String {
        format!("<Request {} {}>", self.d.method, self.d.path)
    }
}

struct ValidationError {
    loc: Vec<Loc>,
    err: VErr,
    /// what was sent, when it is small (a scalar): never a copy of a big body
    input: Option<Value>,
}

#[derive(Clone)]
enum Loc {
    Key(String),
    Index(usize),
}

impl From<&str> for Loc {
    fn from(s: &str) -> Loc {
        Loc::Key(s.to_owned())
    }
}

/// pydantic's error type and message
type VErr = (&'static str, String);

fn verr(ty: &'static str, msg: impl Into<String>) -> VErr {
    (ty, msg.into())
}

fn small_input(v: &Value) -> Option<Value> {
    match v {
        Value::String(s) if s.len() > 200 => None,
        Value::Array(_) | Value::Object(_) => None,
        v => Some(v.clone()),
    }
}

/// `a=1; b=2` -> pairs
fn cookie_pairs(v: &str) -> impl Iterator<Item = (&str, &str)> {
    v.split(';').filter_map(|p| p.split_once('=')).map(|(k, v)| (k.trim(), v.trim().trim_matches('"')))
}

fn coerce_str(kind: &Kind, raw: &str) -> Result<Value, VErr> {
    match kind {
        Kind::Int => raw
            .parse::<i64>()
            .map(Value::from)
            .map_err(|_| verr("int_parsing", "Input should be a valid integer, unable to parse string as an integer")),
        Kind::Float => raw
            .parse::<f64>()
            .ok()
            .and_then(serde_json::Number::from_f64)
            .map(Value::Number)
            .ok_or_else(|| verr("float_parsing", "Input should be a valid number, unable to parse string as a number")),
        Kind::Bool => match raw.to_ascii_lowercase().as_str() {
            "true" | "1" | "yes" | "on" => Ok(Value::Bool(true)),
            "false" | "0" | "no" | "off" => Ok(Value::Bool(false)),
            _ => Err(verr("bool_parsing", "Input should be a valid boolean, unable to interpret input")),
        },
        Kind::Iso(k) => {
            if valid_iso(raw, k.date_only) {
                Ok(Value::String(raw.to_owned()))
            } else {
                Err(iso_msg(k))
            }
        }
        Kind::Choice(c) => c
            .values
            .iter()
            .find(|v| match v {
                Value::String(s) => s == raw,
                Value::Number(n) => n.as_i64().is_some_and(|n| raw.parse::<i64>() == Ok(n)),
                Value::Bool(b) => raw.eq_ignore_ascii_case(if *b { "true" } else { "false" }),
                _ => false,
            })
            .cloned()
            .ok_or_else(|| choice_msg(c)),
        Kind::Constrained(inner, c) => {
            let v = coerce_str(inner, raw)?;
            match check_constraints(&v, c) {
                Some(msg) => Err(msg),
                None => Ok(v),
            }
        }
        Kind::Optional(inner) => coerce_str(inner, raw),
        _ => Ok(Value::String(raw.to_owned())),
    }
}

/// `?tag=a&tag=b` for a `list[...]` query param; item errors go to `errs` with their index.
fn coerce_query_list(kind: &Kind, vals: &[String], name: &str, errs: &mut Vec<ValidationError>) -> Result<Value, VErr> {
    let kind = match kind {
        Kind::Optional(k) => k.as_ref(),
        k => k,
    };
    let (inner, cons) = match kind {
        Kind::Constrained(k, c) => (k.as_ref(), Some(c)),
        k => (k, None),
    };
    let Kind::List(item_kind) = inner else {
        return Err(verr("list_type", "Input should be a valid list"));
    };
    let mut out = Vec::with_capacity(vals.len());
    let mut bad = false;
    for (i, raw) in vals.iter().enumerate() {
        match coerce_str(item_kind, raw) {
            Ok(v) => out.push(v),
            Err(err) => {
                bad = true;
                if errs.len() < MAX_VALIDATION_ERRORS {
                    errs.push(ValidationError { loc: vec!["query".into(), name.into(), Loc::Index(i)], err, input: small_input(&Value::String(raw.clone())) });
                }
            }
        }
    }
    if bad {
        return Err(verr("", ""));
    }
    let v = Value::Array(out);
    match cons.and_then(|c| check_constraints(&v, c)) {
        Some(msg) => Err(msg),
        None => Ok(v),
    }
}

fn is_list(k: &Kind) -> bool {
    match k {
        Kind::List(_) => true,
        Kind::Constrained(inner, _) | Kind::Optional(inner) => is_list(inner),
        _ => false,
    }
}

fn fmt_num(x: f64) -> String {
    if x.fract() == 0.0 && x.abs() < 1e15 { format!("{}", x as i64) } else { format!("{x}") }
}

/// Pydantic-style messages for ge/gt/le/lt and min/max length.
fn check_constraints(v: &Value, c: &Constraints) -> Option<VErr> {
    if let Some(n) = v.as_f64().filter(|_| v.is_number()) {
        if let Some(b) = c.ge.filter(|b| !(n >= *b)) {
            return Some(verr("greater_than_equal", format!("Input should be greater than or equal to {}", fmt_num(b))));
        }
        if let Some(b) = c.gt.filter(|b| !(n > *b)) {
            return Some(verr("greater_than", format!("Input should be greater than {}", fmt_num(b))));
        }
        if let Some(b) = c.le.filter(|b| !(n <= *b)) {
            return Some(verr("less_than_equal", format!("Input should be less than or equal to {}", fmt_num(b))));
        }
        if let Some(b) = c.lt.filter(|b| !(n < *b)) {
            return Some(verr("less_than", format!("Input should be less than {}", fmt_num(b))));
        }
    }
    let (len, is_str) = match v {
        Value::String(s) => (s.chars().count(), true),
        Value::Array(a) => (a.len(), false),
        _ => return None,
    };
    let s = |n: usize| if n == 1 { "" } else { "s" };
    if let Some(m) = c.min_len.filter(|m| len < *m) {
        return Some(if is_str {
            verr("string_too_short", format!("String should have at least {m} character{}", s(m)))
        } else {
            verr("too_short", format!("List should have at least {m} item{} after validation, not {len}", s(m)))
        });
    }
    if let Some(m) = c.max_len.filter(|m| len > *m) {
        return Some(if is_str {
            verr("string_too_long", format!("String should have at most {m} character{}", s(m)))
        } else {
            verr("too_long", format!("List should have at most {m} item{} after validation, not {len}", s(m)))
        });
    }
    None
}

fn choice_msg(c: &ChoiceKind) -> VErr {
    let items: Vec<String> = c
        .values
        .iter()
        .map(|v| match v {
            Value::String(s) => format!("'{s}'"),
            other => other.to_string(),
        })
        .collect();
    let msg = match items.len() {
        0 => "Input should be one of no values".into(),
        1 => format!("Input should be {}", items[0]),
        n => format!("Input should be {} or {}", items[..n - 1].join(", "), items[n - 1]),
    };
    (if c.factory.is_some() { "enum" } else { "literal_error" }, msg)
}

fn iso_msg(k: &IsoKind) -> VErr {
    if k.date_only {
        verr("date_from_datetime_parsing", "Input should be a valid date in the format YYYY-MM-DD")
    } else {
        verr("datetime_from_date_parsing", "Input should be a valid datetime (ISO 8601, e.g. 2026-12-19T09:30:00Z)")
    }
}

fn days_in_month(y: u32, m: u32) -> u32 {
    match m {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 if (y % 4 == 0 && y % 100 != 0) || y % 400 == 0 => 29,
        2 => 28,
        _ => 0,
    }
}

fn num2(b: &[u8]) -> Option<u32> {
    (b.len() == 2 && b.iter().all(u8::is_ascii_digit)).then(|| ((b[0] - b'0') * 10 + (b[1] - b'0')) as u32)
}

/// ISO 8601 as accepted by Python's date/datetime.fromisoformat (the common forms):
/// YYYY-MM-DD, optionally followed (datetime only) by T|space HH:MM[:SS[.ffffff]] [Z|+HH:MM|+HHMM].
fn valid_iso(s: &str, date_only: bool) -> bool {
    let b = s.as_bytes();
    if b.len() < 10 || !b[..4].iter().all(u8::is_ascii_digit) || b[4] != b'-' || b[7] != b'-' {
        return false;
    }
    let y: u32 = s[..4].parse().unwrap_or(0);
    let (Some(m), Some(d)) = (num2(&b[5..7]), num2(&b[8..10])) else { return false };
    if y == 0 || !(1..=12).contains(&m) || d == 0 || d > days_in_month(y, m) {
        return false;
    }
    if b.len() == 10 {
        return true;
    }
    if date_only || !matches!(b[10], b'T' | b't' | b' ') {
        return false;
    }
    let t = &b[11..];
    if t.len() < 5 || t[2] != b':' {
        return false;
    }
    let (Some(hh), Some(mm)) = (num2(&t[..2]), num2(&t[3..5])) else { return false };
    if hh > 23 || mm > 59 {
        return false;
    }
    let mut i = 5;
    if i < t.len() && t[i] == b':' {
        match t.get(i + 1..i + 3).and_then(num2) {
            Some(ss) if ss <= 59 => i += 3,
            _ => return false,
        }
        if i < t.len() && (t[i] == b'.' || t[i] == b',') {
            let digits = t[i + 1..].iter().take_while(|c| c.is_ascii_digit()).count();
            if !(1..=6).contains(&digits) {
                return false;
            }
            i += 1 + digits;
        }
    }
    let tz = &t[i..];
    match tz.first() {
        None => true,
        Some(b'Z' | b'z') => tz.len() == 1,
        Some(b'+' | b'-') => {
            let z = &tz[1..];
            let (h, m) = match z.len() {
                5 if z[2] == b':' => (num2(&z[..2]), num2(&z[3..5])),
                4 => (num2(&z[..2]), num2(&z[2..4])),
                _ => (None, None),
            };
            matches!((h, m), (Some(h), Some(m)) if h <= 23 && m <= 59)
        }
        _ => false,
    }
}

fn validate_json(kind: &Kind, v: &Value, loc: &mut Vec<Loc>, errs: &mut Vec<ValidationError>) {
    if errs.len() >= MAX_VALIDATION_ERRORS {
        return;
    }
    let err = |loc: &Vec<Loc>, e: VErr, errs: &mut Vec<ValidationError>| {
        if errs.len() < MAX_VALIDATION_ERRORS {
            errs.push(ValidationError { loc: loc.clone(), input: if e.0 == "missing" { None } else { small_input(v) }, err: e })
        }
    };
    match kind {
        // the last four are only used for forms, see form::value
        Kind::Any | Kind::Upload(_) | Kind::Bytes | Kind::FormAny(_) | Kind::FormAll(_) => {}
        Kind::Dict => {
            if !v.is_object() {
                err(loc, verr("dict_type", "Input should be a valid dictionary"), errs)
            }
        }
        Kind::Optional(inner) => {
            if !v.is_null() {
                validate_json(inner, v, loc, errs)
            }
        }
        Kind::Int => {
            if !(v.is_i64() || v.is_u64()) {
                err(loc, verr("int_type", "Input should be a valid integer"), errs)
            }
        }
        Kind::Float => {
            if !v.is_number() {
                err(loc, verr("float_type", "Input should be a valid number"), errs)
            }
        }
        Kind::Str => {
            if !v.is_string() {
                err(loc, verr("string_type", "Input should be a valid string"), errs)
            }
        }
        Kind::Bool => {
            if !v.is_boolean() {
                err(loc, verr("bool_type", "Input should be a valid boolean"), errs)
            }
        }
        Kind::List(inner) => match v.as_array() {
            Some(items) => {
                for (i, item) in items.iter().enumerate() {
                    loc.push(Loc::Index(i));
                    validate_json(inner, item, loc, errs);
                    loc.pop();
                }
            }
            None => err(loc, verr("list_type", "Input should be a valid list"), errs),
        },
        Kind::Iso(k) => match v.as_str() {
            Some(s) if valid_iso(s, k.date_only) => {}
            _ => err(loc, iso_msg(k), errs),
        },
        Kind::Choice(c) => {
            if !c.values.iter().any(|x| x == v) {
                err(loc, choice_msg(c), errs)
            }
        }
        Kind::Constrained(inner, c) => {
            let before = errs.len();
            validate_json(inner, v, loc, errs);
            if errs.len() == before {
                if let Some(msg) = check_constraints(v, c) {
                    err(loc, msg, errs)
                }
            }
        }
        Kind::Model(m) => match v.as_object() {
            Some(obj) => {
                for f in &m.fields {
                    loc.push(Loc::Key(f.name.clone()));
                    match obj.get(&f.name) {
                        Some(fv) => validate_json(&f.kind, fv, loc, errs),
                        None if f.required => err(loc, verr("missing", "Field required"), errs),
                        None => {}
                    }
                    loc.pop();
                }
            }
            None => err(loc, verr("model_attributes_type", "Input should be a valid dictionary or object to extract fields from"), errs),
        },
    }
}

fn parse_query_multi(q: &str) -> HashMap<String, Vec<String>> {
    let mut out: HashMap<String, Vec<String>> = HashMap::new();
    for pair in q.split('&').filter(|s| !s.is_empty()) {
        let (k, v) = pair.split_once('=').unwrap_or((pair, ""));
        out.entry(percent_decode(k)).or_default().push(percent_decode(v));
    }
    out
}

fn parse_query(q: &str) -> HashMap<String, String> {
    let mut out = HashMap::new();
    for pair in q.split('&').filter(|s| !s.is_empty()) {
        let (k, v) = pair.split_once('=').unwrap_or((pair, ""));
        out.entry(percent_decode(k)).or_insert_with(|| percent_decode(v));
    }
    out
}

fn percent_decode(s: &str) -> String {
    let b = s.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        match b[i] {
            b'+' => out.push(b' '),
            b'%' if i + 2 < b.len() => {
                match std::str::from_utf8(&b[i + 1..i + 3]).ok().and_then(|h| u8::from_str_radix(h, 16).ok()).ok_or(()) {
                    Ok(byte) => {
                        out.push(byte);
                        i += 2;
                    }
                    Err(_) => out.push(b'%'),
                }
            }
            c => out.push(c),
        }
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

// ----------------------------------------------------- Rust <-> Python values

fn json_to_py<'py>(py: Python<'py>, v: &Value) -> PyResult<Bound<'py, PyAny>> {
    Ok(match v {
        Value::Null => py.None().into_bound(py),
        Value::Bool(b) => PyBool::new(py, *b).to_owned().into_any(),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                i.into_pyobject(py)?.into_any()
            } else if let Some(u) = n.as_u64() {
                u.into_pyobject(py)?.into_any()
            } else {
                PyFloat::new(py, n.as_f64().unwrap_or(f64::NAN)).into_any()
            }
        }
        Value::String(s) => PyString::new(py, s).into_any(),
        Value::Array(a) => {
            let l = PyList::empty(py);
            for item in a {
                l.append(json_to_py(py, item)?)?;
            }
            l.into_any()
        }
        Value::Object(o) => {
            let d = PyDict::new(py);
            for (k, item) in o {
                d.set_item(k, json_to_py(py, item)?)?;
            }
            d.into_any()
        }
    })
}

/// Convert validated JSON into the Python value the handler asked for
/// (builds nested dataclass / pydantic instances through their factories).
fn typed_to_py<'py>(py: Python<'py>, kind: &Kind, v: &Value) -> PyResult<Bound<'py, PyAny>> {
    match (kind, v) {
        (Kind::Model(m), Value::Object(o)) => {
            let d = PyDict::new(py);
            for f in &m.fields {
                if let Some(fv) = o.get(&f.name) {
                    d.set_item(&f.name, typed_to_py(py, &f.kind, fv)?)?;
                }
            }
            match &m.factory {
                Some(factory) => factory.bind(py).call((), Some(&d)),
                None => Ok(d.into_any()),
            }
        }
        (Kind::List(inner), Value::Array(items)) => {
            let l = PyList::empty(py);
            for item in items {
                l.append(typed_to_py(py, inner, item)?)?;
            }
            Ok(l.into_any())
        }
        (Kind::Float, Value::Number(n)) => Ok(PyFloat::new(py, n.as_f64().unwrap_or(0.0)).into_any()),
        (Kind::Iso(k), Value::String(s)) => k.factory.bind(py).call1((s.as_str(),)),
        (Kind::Choice(c), _) => match &c.factory {
            Some(f) => f.bind(py).call1((json_to_py(py, v)?,)),
            None => json_to_py(py, v),
        },
        (Kind::Constrained(inner, _), _) => typed_to_py(py, inner, v),
        (Kind::Optional(inner), v) if !v.is_null() => typed_to_py(py, inner, v),
        _ => json_to_py(py, v),
    }
}

/// Encode a Python return value straight into JSON bytes.
fn write_json(obj: &Bound<'_, PyAny>, out: &mut Vec<u8>, depth: u32) -> PyResult<()> {
    if depth > 64 {
        return Err(PyValueError::new_err("response nesting too deep"));
    }
    if obj.is_none() {
        out.extend_from_slice(b"null");
    } else if let Ok(b) = obj.cast::<PyBool>() {
        out.extend_from_slice(if b.is_true() { b"true" } else { b"false" });
    } else if let Ok(i) = obj.cast::<PyInt>() {
        match i.extract::<i64>() {
            Ok(v) => out.extend_from_slice(itoa::Buffer::new().format(v).as_bytes()),
            Err(_) => out.extend_from_slice(i.str()?.to_str()?.as_bytes()),
        }
    } else if let Ok(f) = obj.cast::<PyFloat>() {
        let v = f.value();
        if v.is_finite() {
            serde_json::to_writer(&mut *out, &v).map_err(to_pyerr)?;
        } else {
            out.extend_from_slice(b"null");
        }
    } else if let Ok(s) = obj.cast::<PyString>() {
        serde_json::to_writer(&mut *out, s.to_str()?).map_err(to_pyerr)?;
    } else if let Ok(d) = obj.cast::<PyDict>() {
        write_dict(d, out, depth)?;
    } else if let Ok(l) = obj.cast::<PyList>() {
        write_list(l, out, depth)?;
    } else if let Ok(t) = obj.cast::<PyTuple>() {
        out.push(b'[');
        for (n, v) in t.iter().enumerate() {
            if n > 0 {
                out.push(b',');
            }
            write_json(&v, out, depth + 1)?;
        }
        out.push(b']');
    } else if let Ok(raw) = obj.getattr("__salama_raw_json__") {
        // salama.RawJSON: JSON text made elsewhere (e.g. Postgres.fetch_json), written as is
        out.extend_from_slice(raw.cast::<PyBytes>()?.as_bytes());
    } else if let Ok(d) = obj.getattr("__dict__") {
        // dataclass / pydantic model / plain object: encode its public fields
        let d = d.cast::<PyDict>()?;
        if let Some(v) = d.get_item("_value_")? {
            return write_json(&v, out, depth + 1); // Enum member: its value
        }
        if needs_dump(obj)? {
            return write_json(&py_encode(obj)?, out, depth + 1);
        }
        out.push(b'{');
        let mut first = true;
        for (k, v) in d.iter() {
            let key = k.str()?;
            let key = key.to_str()?;
            if key.starts_with('_') {
                continue;
            }
            if !first {
                out.push(b',');
            }
            first = false;
            serde_json::to_writer(&mut *out, key).map_err(to_pyerr)?;
            out.push(b':');
            write_json(&v, out, depth + 1)?;
        }
        out.push(b'}');
    } else if let Ok(iso) = obj.getattr("isoformat") {
        // datetime / date / time; UTC as "Z" like pydantic (FastAPI) writes it
        let s = iso.call0()?;
        let text = s.cast::<PyString>()?.to_str()?;
        let text = match text.strip_suffix("+00:00") {
            Some(base) => std::borrow::Cow::Owned(format!("{base}Z")),
            None => std::borrow::Cow::Borrowed(text),
        };
        serde_json::to_writer(&mut *out, text.as_ref()).map_err(to_pyerr)?;
    } else {
        // UUID, Decimal, set, Path...: salama._encode gives a plain value or raises
        return write_json(&py_encode(obj)?, out, depth + 1);
    }
    Ok(())
}

/// Write a str, int, float, bool or None of exactly that type; false: it is something else.
/// Runs no Python code and takes no lock, so a borrowed reference is enough.
unsafe fn write_leaf(o: *mut pyo3::ffi::PyObject, out: &mut Vec<u8>) -> bool {
    use pyo3::ffi;
    unsafe {
        let t = ffi::Py_TYPE(o);
        if t == &raw mut ffi::PyUnicode_Type {
            // Free-threaded: asking for the UTF-8 of a str that is not ASCII may wait for a lock, and
            // so let go of the dict's. ASCII text follows its header; anything else goes the slow way.
            #[cfg(Py_GIL_DISABLED)]
            if ffi::PyUnicode_DATA(o).cast::<u8>().offset_from(o.cast::<u8>()) != size_of::<ffi::PyASCIIObject>() as isize {
                return false;
            }
            let mut n = 0;
            let p = ffi::PyUnicode_AsUTF8AndSize(o, &mut n);
            if p.is_null() {
                ffi::PyErr_Clear(); // a lone surrogate: the slow way reports it
                return false;
            }
            let s = std::str::from_utf8_unchecked(std::slice::from_raw_parts(p.cast::<u8>(), n as usize));
            serde_json::to_writer(&mut *out, s).is_ok()
        } else if t == &raw mut ffi::PyLong_Type {
            let mut over = 0;
            let v = ffi::PyLong_AsLongLongAndOverflow(o, &mut over);
            if over != 0 {
                return false;
            }
            out.extend_from_slice(itoa::Buffer::new().format(v).as_bytes());
            true
        } else if t == &raw mut ffi::PyFloat_Type {
            let v = ffi::PyFloat_AS_DOUBLE(o);
            if v.is_finite() { serde_json::to_writer(&mut *out, &v).is_ok() } else { out.extend_from_slice(b"null"); true }
        } else if o == ffi::Py_None() {
            out.extend_from_slice(b"null");
            true
        } else if o == ffi::Py_True() {
            out.extend_from_slice(b"true");
            true
        } else if o == ffi::Py_False() {
            out.extend_from_slice(b"false");
            true
        } else {
            false
        }
    }
}

/// One lock for the whole dict instead of one (and two reference counts) per item: on
/// free-threaded Python threads that send the same dict fought over those.
fn write_dict(d: &Bound<'_, PyDict>, out: &mut Vec<u8>, depth: u32) -> PyResult<()> {
    use pyo3::ffi;
    let py = d.py();
    out.push(b'{');
    pyo3::sync::critical_section::with_critical_section(d, || -> PyResult<()> {
        let (mut pos, mut k, mut v) = (0, std::ptr::null_mut(), std::ptr::null_mut());
        let len = d.len();
        let mut first = true;
        // SAFETY: the dict is locked. Leaves are written from borrowed references; anything that may
        // run Python (and so release the lock) gets references of its own first.
        unsafe {
            while ffi::PyDict_Next(d.as_ptr(), &mut pos, &mut k, &mut v) != 0 {
                if !first {
                    out.push(b',');
                }
                first = false;
                if ffi::Py_TYPE(k) == &raw mut ffi::PyUnicode_Type && write_leaf(k, out) {
                    out.push(b':');
                    if write_leaf(v, out) {
                        continue;
                    }
                    let v = Bound::from_borrowed_ptr(py, v);
                    write_json(&v, out, depth + 1)?;
                } else {
                    let (k, v) = (Bound::from_borrowed_ptr(py, k), Bound::from_borrowed_ptr(py, v));
                    serde_json::to_writer(&mut *out, k.str()?.to_str()?).map_err(to_pyerr)?;
                    out.push(b':');
                    write_json(&v, out, depth + 1)?;
                }
                if d.len() != len {
                    return Err(PyRuntimeError::new_err("dictionary changed size during iteration"));
                }
            }
        }
        Ok(())
    })?;
    out.push(b'}');
    Ok(())
}

fn write_list(l: &Bound<'_, PyList>, out: &mut Vec<u8>, depth: u32) -> PyResult<()> {
    use pyo3::ffi;
    let py = l.py();
    out.push(b'[');
    pyo3::sync::critical_section::with_critical_section(l, || -> PyResult<()> {
        let mut i = 0;
        // SAFETY: as in write_dict; the length is read again for every item
        unsafe {
            while i < ffi::PyList_GET_SIZE(l.as_ptr()) {
                if i > 0 {
                    out.push(b',');
                }
                let v = ffi::PyList_GET_ITEM(l.as_ptr(), i);
                if !write_leaf(v, out) {
                    let v = Bound::from_borrowed_ptr(py, v);
                    write_json(&v, out, depth + 1)?;
                }
                i += 1;
            }
        }
        Ok(())
    })?;
    out.push(b']');
    Ok(())
}

/// salama._encode(obj)
fn py_encode<'py>(obj: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
    static F: pyo3::sync::PyOnceLock<Py<PyAny>> = pyo3::sync::PyOnceLock::new();
    let py = obj.py();
    let f = F.get_or_try_init(py, || Ok::<_, PyErr>(py.import("salama")?.getattr("_encode")?.unbind()))?;
    f.bind(py).call1((obj,))
}

/// Is this a pydantic model whose JSON is not just its fields (aliases, computed fields,
/// serializers)? Asked from Python once per class and thread.
fn needs_dump(obj: &Bound<'_, PyAny>) -> PyResult<bool> {
    thread_local! {
        // the class is kept alive, so its address stays its own
        static SEEN: std::cell::RefCell<HashMap<usize, (Py<PyAny>, bool)>> = std::cell::RefCell::new(HashMap::new());
    }
    let ty = obj.get_type();
    let key = ty.as_ptr() as usize;
    if let Some(v) = SEEN.with(|m| m.borrow().get(&key).map(|x| x.1)) {
        return Ok(v);
    }
    let v: bool = obj.py().import("salama")?.getattr("_needs_dump")?.call1((&ty,))?.extract()?;
    SEEN.with(|m| m.borrow_mut().insert(key, (ty.into_any().unbind(), v)));
    Ok(v)
}

fn to_pyerr(e: serde_json::Error) -> PyErr {
    PyValueError::new_err(e.to_string())
}

// ------------------------------------------------------------------ handling

type RespBody = http_body_util::combinators::UnsyncBoxBody<Bytes, std::io::Error>;
type Resp = Response<RespBody>;

/// A response body that is already in memory.
fn full(b: impl Into<Bytes>) -> RespBody {
    Full::new(b.into()).map_err(|never: Infallible| match never {}).boxed_unsync()
}

/// A file sent in 64 KiB chunks as the client reads it (big static files are not loaded whole).
struct FileBody {
    file: tokio::fs::File,
    left: u64,
}

impl hyper::body::Body for FileBody {
    type Data = Bytes;
    type Error = std::io::Error;

    fn poll_frame(
        mut self: std::pin::Pin<&mut Self>,
        cx: &mut std::task::Context<'_>,
    ) -> std::task::Poll<Option<Result<hyper::body::Frame<Bytes>, std::io::Error>>> {
        use std::task::Poll;
        use tokio::io::AsyncRead;
        if self.left == 0 {
            return Poll::Ready(None);
        }
        let mut buf = vec![0u8; self.left.min(64 * 1024) as usize];
        let mut rb = tokio::io::ReadBuf::new(&mut buf);
        match std::pin::Pin::new(&mut self.file).poll_read(cx, &mut rb) {
            Poll::Pending => Poll::Pending,
            Poll::Ready(Err(e)) => Poll::Ready(Some(Err(e))),
            Poll::Ready(Ok(())) => {
                let n = rb.filled().len();
                if n == 0 {
                    // the file got shorter after Content-Length was sent: end the connection
                    return Poll::Ready(Some(Err(std::io::ErrorKind::UnexpectedEof.into())));
                }
                self.left -= n as u64;
                buf.truncate(n);
                Poll::Ready(Some(Ok(hyper::body::Frame::data(Bytes::from(buf)))))
            }
        }
    }

    fn is_end_stream(&self) -> bool {
        self.left == 0
    }

    fn size_hint(&self) -> hyper::body::SizeHint {
        hyper::body::SizeHint::with_exact(self.left)
    }
}

fn respond(status: StatusCode, ctype: &'static str, body: impl Into<Bytes>) -> Resp {
    let mut r = Response::new(full(body.into()));
    *r.status_mut() = status;
    r.headers_mut().insert(CONTENT_TYPE, HeaderValue::from_static(ctype));
    r
}

fn json_error(status: StatusCode, detail: &str) -> Resp {
    let body = serde_json::json!({ "detail": detail }).to_string();
    respond(status, "application/json", body)
}

fn error_list(errs: Vec<ValidationError>) -> Value {
    errs.into_iter()
        .map(|e| {
            let loc: Vec<Value> = e
                .loc
                .into_iter()
                .map(|l| match l {
                    Loc::Key(k) => Value::String(k),
                    Loc::Index(i) => Value::from(i),
                })
                .collect();
            let mut o = serde_json::json!({ "type": e.err.0, "loc": loc, "msg": e.err.1 });
            if let Some(v) = e.input {
                o["input"] = v;
            }
            if let Some(v) = error_ctx(e.err.0, &e.err.1) {
                o["ctx"] = v;
            }
            o
        })
        .collect()
}

/// pydantic's `ctx`: the limit of an error, as a value (clients build their own messages with it).
fn error_ctx(ty: &str, msg: &str) -> Option<Value> {
    let last = || msg.rsplit(' ').next().and_then(|n| serde_json::from_str::<Value>(n).ok()).filter(Value::is_number);
    let after = |s: &str| msg.split_once(s).and_then(|(_, r)| r.split(' ').next()).and_then(|n| n.parse::<u64>().ok());
    Some(match ty {
        "greater_than_equal" => serde_json::json!({ "ge": last()? }),
        "greater_than" => serde_json::json!({ "gt": last()? }),
        "less_than_equal" => serde_json::json!({ "le": last()? }),
        "less_than" => serde_json::json!({ "lt": last()? }),
        "string_too_short" => serde_json::json!({ "min_length": after("at least ")? }),
        "string_too_long" => serde_json::json!({ "max_length": after("at most ")? }),
        "too_short" => serde_json::json!({ "field_type": "List", "min_length": after("at least ")?, "actual_length": last()? }),
        "too_long" => serde_json::json!({ "field_type": "List", "max_length": after("at most ")?, "actual_length": last()? }),
        "literal_error" | "enum" => serde_json::json!({ "expected": msg.strip_prefix("Input should be ")? }),
        _ => return None,
    })
}

fn validation_response(errs: Vec<ValidationError>) -> Resp {
    respond(
        StatusCode::UNPROCESSABLE_ENTITY,
        "application/json",
        serde_json::json!({ "detail": error_list(errs) }).to_string(),
    )
}

async fn handle_with_cors(app: Arc<App>, req: Request<Incoming>) -> Result<Resp, Infallible> {
    let Some(cors) = &app.cors else {
        return handle(app.clone(), req).await;
    };
    let Some(origin) = req.headers().get(ORIGIN).and_then(|v| v.to_str().ok()).map(str::to_owned) else {
        return handle(app.clone(), req).await;
    };
    if req.method() == Method::OPTIONS && req.headers().contains_key("access-control-request-method") {
        return Ok(cors.preflight(&origin, req.headers().get("access-control-request-headers")));
    }
    let mut resp = handle(app.clone(), req).await?;
    cors.decorate(&origin, &mut resp);
    Ok(resp)
}

/// Read the rest of a refused upload and throw it away while the 413 is on its way. Closing the
/// connection with unread input resets it, and the client would see that instead of the answer.
fn discard(mut body: Incoming) {
    const MOST: usize = 1 << 30;
    tokio::spawn(tokio::time::timeout(Duration::from_secs(20), async move {
        let mut seen = 0;
        while let Some(Ok(frame)) = body.frame().await {
            seen += frame.data_ref().map_or(0, |d| d.len());
            if seen > MOST {
                break;
            }
        }
    }));
}

/// The other end of the connection, in the extensions of each request.
#[derive(Clone, Copy)]
struct Peer(SocketAddr);

async fn handle(app: Arc<App>, mut req: Request<Incoming>) -> Result<Resp, Infallible> {
    let path = req.uri().path().to_owned();
    let peer = req.extensions().get::<Peer>().map_or_else(|| SocketAddr::from(([127, 0, 0, 1], 0)), |p| p.0);
    // a WebSocket upgrade goes to the @app.websocket route of the path, if there is one
    let is_upgrade = req.headers().get(UPGRADE).is_some_and(|v| v.as_bytes().eq_ignore_ascii_case(b"websocket"));
    let ws_match = if is_upgrade {
        app.routers.get(&*ws::WS_METHOD).and_then(|r| r.at(&path).ok()).map(|m| {
            (*m.value, m.params.iter().map(|(k, v)| (k.to_owned(), v.to_owned())).collect::<Vec<_>>())
        })
    } else {
        None
    };
    if !app.mounts.is_empty() {
        let own = match &ws_match {
            Some((ix, _)) => Some(*ix),
            None if is_upgrade => None,
            None => app.routers.get(req.method()).and_then(|r| r.at(&path).ok()).map(|m| *m.value),
        };
        if let Some((m, rest)) = mount_of(&app, &path, own) {
            return handle_mounted(m, rest, req).await;
        }
    }
    let root = root_of(&req).to_owned();
    let mut problem = None;
    let mut missed: Option<String> = None;
    let mut refused = None;
    let (route_ix, raw_params): (usize, Vec<(String, String)>) = match ws_match {
        Some(m) => m,
        None => {
            let matched = app.routers.get(req.method()).and_then(|r| r.at(&path).ok());
            match matched {
                Some(m) => (*m.value, m.params.iter().map(|(k, v)| (k.to_owned(), v.to_owned())).collect()),
                None => match (not_found(&app, &req).await, app.fallback.filter(|_| app.fallback_all)) {
                    (Ok(r), _) => return Ok(r),
                    (Err(allow), Some(ix)) => {
                        problem = Some(Problem::NoRoute(allow));
                        (ix, Vec::new())
                    }
                    (Err(None), None) => return Ok(json_error(StatusCode::NOT_FOUND, "Not Found")),
                    (Err(Some(allow)), None) => {
                        let mut r = json_error(StatusCode::METHOD_NOT_ALLOWED, "Method Not Allowed");
                        if let Ok(v) = HeaderValue::from_str(&allow) {
                            r.headers_mut().insert(hyper::header::ALLOW, v);
                        }
                        return Ok(r);
                    }
                },
            }
        }
    };
    let mut route_ix = route_ix;
    let mut route = &app.routes[route_ix];
    // WebSocket: check the handshake now; the handler decides (accept) later
    let mut ws_up = match &route.ws {
        Some(cfg) => match ws::check_request(&req, cfg, app.limits.max_connections) {
            Ok(key) => Some((key, hyper::upgrade::on(&mut req))),
            Err(r) => return Ok(r),
        },
        None => None,
    };
    let path_params: Vec<(String, String)> =
        raw_params.iter().map(|(k, v)| (k.clone(), percent_decode(v))).collect();

    // Only parse what this route's plan says the handler uses.
    let query = if route.needs_query {
        parse_query(req.uri().query().unwrap_or(""))
    } else {
        HashMap::new()
    };
    let query_multi = if route.needs_query_multi {
        parse_query_multi(req.uri().query().unwrap_or(""))
    } else {
        HashMap::new()
    };
    // the route that answers in Python when the input is wrong
    let fallback = app.fallback.filter(|_| app.fallback_all || route.guard);
    let raw_headers: Vec<(String, String)> = if route.needs_headers || route.needs_request || fallback.is_some() {
        req.headers()
            .iter()
            .filter_map(|(k, v)| v.to_str().ok().map(|v| (k.as_str().to_owned(), v.to_owned())))
            .collect()
    } else {
        Vec::new()
    };
    let headers: HashMap<String, String> = if route.needs_headers {
        raw_headers.iter().map(|(k, v)| (k.replace('-', "_"), v.clone())).collect()
    } else {
        HashMap::new()
    };
    let (method, query_string) = if route.needs_request || fallback.is_some() {
        (req.method().as_str().to_owned(), req.uri().query().unwrap_or("").to_owned())
    } else {
        (String::new(), String::new())
    };
    let form_type = if route.needs_form {
        req.headers().get(CONTENT_TYPE).map(|v| String::from_utf8_lossy(v.as_bytes()).into_owned()).unwrap_or_default()
    } else {
        String::new()
    };
    let bytes = if (route.needs_body || route.needs_form || route.needs_request) && route.ws.is_none() && problem.is_none() {
        let lim = app.limits;
        let declared = req.headers().get(CONTENT_LENGTH).and_then(|v| v.to_str().ok()).and_then(|v| v.parse::<u64>().ok());
        let expects = req.headers().contains_key(hyper::header::EXPECT); // it sends the body only when asked to
        let mut incoming = req.into_body();
        if declared.is_some_and(|n| n > lim.max_body as u64) {
            if !expects {
                discard(incoming);
            }
            return Ok(json_error(StatusCode::PAYLOAD_TOO_LARGE, "Request body too large"));
        }
        let body = http_body_util::Limited::new(&mut incoming, lim.max_body);
        let read = tokio::time::timeout(lim.body_timeout, body.collect()).await;
        match read {
            Ok(Ok(b)) => b.to_bytes(),
            Ok(Err(e)) if e.is::<http_body_util::LengthLimitError>() => {
                discard(incoming);
                return Ok(json_error(StatusCode::PAYLOAD_TOO_LARGE, "Request body too large"))
            }
            Ok(Err(_)) => return Ok(json_error(StatusCode::BAD_REQUEST, "Could not read body")),
            Err(_) => return Ok(json_error(StatusCode::REQUEST_TIMEOUT, "Request body not received in time")),
        }
    } else {
        Bytes::new()
    };
    // One pydantic model is the whole body: pydantic parses, checks and builds it in one go, where the
    // handler is called. When it refuses, Rust finds out why (and writes the 422).
    let raw_body = route.parse_body.is_some() && !bytes.is_empty() && plain_numbers(&bytes);
    let (mut body, bad_json) = if route.needs_body && !raw_body { read_json(&bytes) } else { (None, None) };

    let form = if route.needs_form {
        match form::parse(&form_type, &bytes) {
            Ok(f) => Arc::new(f),
            Err(msg) => return Ok(json_error(StatusCode::BAD_REQUEST, &msg)),
        }
    } else {
        Arc::new(form::Form::new())
    };

    // Validate everything before touching Python.
    let mut errs = Vec::new();
    let mut values = Vec::with_capacity(route.params.len());
    let body_ok = bad_json.is_none();
    errs.extend(bad_json);
    let first_body = route.params.iter().find(|p| p.source == Source::Body);
    let embedded = route.params.iter().any(|p| p.source == Source::Body && first_body.is_some_and(|f| own_name(f) != own_name(p)))
        || route.params.iter().any(|p| p.embed);
    let mut before_raw = 0; // errors found before the parameter of `raw_body`
    let mut marks = Vec::with_capacity(route.params.len()); // errors before each parameter
    for p in &route.params {
        marks.push(errs.len());
        let raw: Option<Result<Value, VErr>> = match p.source {
            Source::Path => path_params.iter().find(|(k, _)| *k == p.name || *k == p.wire).map(|(_, v)| coerce_str(&p.kind, v)),
            Source::Query if route.needs_query_multi && is_list(&p.kind) => {
                query_multi.get(&p.wire).map(|vals| coerce_query_list(&p.kind, vals, &p.wire, &mut errs))
            }
            Source::Query => query.get(&p.wire).map(|v| coerce_str(&p.kind, v)),
            Source::Header => headers.get(&p.header_key).map(|v| coerce_str(&p.kind, v)),
            Source::Cookie => headers
                .get("cookie")
                .and_then(|c| cookie_pairs(c).find(|(k, _)| *k == p.wire))
                .map(|(_, v)| coerce_str(&p.kind, v)),
            Source::Request => {
                values.push(Val::Request);
                continue;
            }
            Source::Form => {
                if matches!(p.kind, Kind::FormAll(_)) {
                    values.push(Val::Form(form.clone()));
                    continue;
                }
                match form::value(&p.kind, &p.wire, &form, &mut errs) {
                    Some(Ok(form::FormVal::One(part))) => {
                        values.push(Val::Part(part));
                        continue;
                    }
                    Some(Ok(form::FormVal::Many(parts))) => {
                        values.push(Val::Parts(parts));
                        continue;
                    }
                    Some(Ok(form::FormVal::Json(v))) => Some(Ok(v)),
                    Some(Err(e)) => Some(Err(e)),
                    None => None,
                }
            }
            Source::Body if raw_body => {
                before_raw = errs.len();
                values.push(Val::Raw(bytes.clone()));
                continue;
            }
            Source::Body => {
                // single body param = whole body (FastAPI default); several = embedded by name
                let v = body.as_mut().and_then(|b| if embedded { b.get_mut(&p.wire) } else { Some(b) });
                match v {
                    // `null` for a whole optional body is the same as no body
                    Some(Value::Null) if !embedded && !p.required => None,
                    Some(v) => {
                        let mut loc: Vec<Loc> = vec!["body".into()];
                        if embedded {
                            loc.push(p.wire.as_str().into());
                        }
                        let before = errs.len();
                        validate_json(&p.kind, v, &mut loc, &mut errs);
                        Some(if errs.len() > before {
                            Err(verr("", ""))
                        } else if p.shared {
                            Ok(v.clone())
                        } else {
                            Ok(v.take())
                        })
                    }
                    None => None,
                }
            }
        };
        let src = match p.source {
            Source::Path => "path",
            Source::Query => "query",
            Source::Header => "header",
            Source::Cookie => "cookie",
            Source::Body | Source::Form => "body",
            Source::Request => "request",
        };
        match raw {
            Some(Ok(v)) => values.push(Val::Json(v)),
            Some(Err(err)) => {
                if !err.0.is_empty() {
                    let sent = match p.source {
                        Source::Path => path_params.iter().find(|(k, _)| *k == p.name || *k == p.wire).map(|(_, v)| v),
                        Source::Query => query.get(&p.wire),
                        _ => None,
                    };
                    let input = sent.and_then(|v| small_input(&Value::String(v.clone())));
                    errs.push(ValidationError { loc: vec![src.into(), p.wire.as_str().into()], err, input });
                }
                values.push(Val::Missing);
            }
            None if p.source == Source::Body && !body_ok => values.push(Val::Missing), // already reported
            None if p.required => {
                let mut loc: Vec<Loc> = vec![src.into()];
                if p.source != Source::Body || embedded {
                    loc.push(p.wire.as_str().into());
                }
                errs.push(ValidationError { loc, err: verr("missing", "Field required"), input: None });
                values.push(Val::Missing);
            }
            None => values.push(Val::Missing),
        }
    }
    let wrong = |i: usize, p: &Param| {
        marks[i] < marks.get(i + 1).copied().unwrap_or(errs.len()) || p.source == Source::Body && !body_ok
    };
    let wrong: Vec<usize> = if errs.is_empty() || fallback.is_none() {
        Vec::new()
    } else {
        route.params.iter().enumerate().filter(|(i, p)| wrong(*i, p)).map(|(i, _)| i).collect()
    };
    if let (Some(ix), true) = (route.parse_body.filter(|_| raw_body), !errs.is_empty()) {
        // the 422 also tells what is wrong with the body
        let (value, more) = check_body(&route.params[ix], &bytes);
        values[ix] = if more.is_empty() { value } else { Val::Invalid };
        let at = if more.first().is_some_and(|e| e.err.0 == "json_invalid") { 0 } else { before_raw };
        errs.splice(at..at, more);
    }
    let raw_body = raw_body && errs.is_empty();
    if !errs.is_empty() {
        let Some(ix) = fallback.filter(|_| route.ws.is_none()) else { return Ok(validation_response(errs)) };
        for i in wrong {
            values[i] = Val::Invalid;
        }
        refused = Some((route_ix, Arc::new(std::sync::Mutex::new(std::mem::take(&mut values)))));
        problem = Some(Problem::Invalid(error_list(errs)));
        missed = Some(route.path.clone());
        route_ix = ix;
        route = &app.routes[ix];
        values = vec![Val::Request];
    }

    let mut ws_conn = route.ws.as_ref().map(|cfg| ws::new_conn(cfg.clone()));
    let mut data = if route.needs_request || raw_body && fallback.is_some() {
        Some(Arc::new(ReqData {
            method,
            path: if root.is_empty() { path } else { root.clone() + &path },
            query: query_string,
            headers: raw_headers,
            path_params,
            body: bytes,
            ws: ws_conn.as_ref().map(|(sh, _)| sh.clone()),
            app: app.clone(),
            peer,
            root,
            problem,
            missed,
            refused,
        }))
    } else {
        None
    };

    // Python only runs the handler and hands back its result. A second round only if pydantic refused
    // the body.
    loop {
        let req_data = data.as_ref().filter(|_| route.needs_request);
        let back = if route.is_async {
            let (tx, rx) = tokio::sync::oneshot::channel::<Resp>();
            let ws_parts = ws_conn.take().map(|(_, pending)| pending).zip(ws_up.take());
            let i = app.next_loop.fetch_add(1, std::sync::atomic::Ordering::Relaxed) % app.loops.len();
            let values = std::mem::take(&mut values);
            LoopQueue::push(&app.loops[i], Job { app: app.clone(), route_ix, values, req: req_data.cloned(), tx });
            if let Some((pending, (key, on_upgrade))) = ws_parts {
                return Ok(ws::handshake(pending, key, on_upgrade, rx).await);
            }
            let r = rx.await.unwrap_or_else(|_| json_error(StatusCode::INTERNAL_SERVER_ERROR, "Internal Server Error"));
            match r.extensions().get::<Arc<Refused>>().and_then(|r| r.0.lock().unwrap().take()) {
                Some(values) => values,
                None => return Ok(settle(r).await),
            }
        } else {
            let run = |values: &mut Vec<Val>, req_data: Option<&Arc<ReqData>>| {
                Python::attach(|py| -> PyResult<Option<Resp>> {
                    if !parse_raw(py, route, values) {
                        return Ok(None);
                    }
                    let args = build_args(py, route, values, req_data)?;
                    let timer = stall::Timer::start(); // after waiting for the GIL
                    let out = call_named(py, route, &args);
                    let r = out.and_then(|out| encode_result(&out));
                    route.cost.record(timer);
                    r.map(Some)
                })
            };
            let result = match *SYNC_MODE {
                SyncMode::Inline => run(&mut values, req_data),
                SyncMode::BlockInPlace => tokio::task::block_in_place(|| run(&mut values, req_data)),
                SyncMode::Auto => app.watch.run(&route.cost, || run(&mut values, req_data)),
            };
            match result {
                Ok(None) => std::mem::take(&mut values),
                Ok(Some(r)) => return Ok(settle(r).await),
                Err(e) => return Ok(Python::attach(|py| error_response(py, e))),
            }
        };
        values = back;
        let Some(ix) = route.parse_body else { unreachable!("only a body can be refused") };
        let Val::Raw(bytes) = &values[ix] else { unreachable!("only a body can be refused") };
        let (value, errs) = check_body(&route.params[ix], bytes);
        if errs.is_empty() {
            values[ix] = value; // Rust is less strict in this case
            continue;
        }
        let Some(fb) = fallback else { return Ok(validation_response(errs)) };
        values[ix] = Val::Invalid;
        let mut d = (**data.as_ref().unwrap()).clone();
        d.problem = Some(Problem::Invalid(error_list(errs)));
        d.missed = Some(route.path.clone());
        d.refused = Some((route_ix, Arc::new(std::sync::Mutex::new(values))));
        data = Some(Arc::new(d));
        route_ix = fb;
        route = &app.routes[fb];
        values = vec![Val::Request];
    }
}

/// The body as JSON, or what is wrong with it. Neither: there is no body.
fn read_json(bytes: &[u8]) -> (Option<Value>, Option<ValidationError>) {
    match serde_json::from_slice::<Value>(bytes) {
        Ok(v) => (Some(v), None),
        Err(_) if bytes.is_empty() => (None, None), // each parameter is missing or has its default
        Err(e) => {
            let loc = vec!["body".into(), Loc::Index(json_error_at(bytes, &e))];
            (None, Some(ValidationError { loc, err: verr("json_invalid", format!("JSON decode error: {e}")), input: None }))
        }
    }
}

/// What Rust makes of a body that is the single parameter `p` (Route::parse_body).
fn check_body(p: &Param, bytes: &[u8]) -> (Val, Vec<ValidationError>) {
    let (body, bad) = read_json(bytes);
    let mut errs: Vec<ValidationError> = bad.into_iter().collect();
    match body {
        // `null` for an optional body is the same as no body
        Some(Value::Null) if !p.required => (Val::Missing, errs),
        Some(v) => {
            validate_json(&p.kind, &v, &mut vec!["body".into()], &mut errs);
            (Val::Json(v), errs)
        }
        None => (Val::Missing, errs),
    }
}

/// Let pydantic parse the body, if that is still to be done. False: it refuses.
fn parse_raw(py: Python<'_>, route: &Route, values: &mut [Val]) -> bool {
    let Some(ix) = route.parse_body else { return true };
    let (Some(Val::Raw(bytes)), Kind::Model(m)) = (values.get(ix), &route.params[ix].kind) else { return true };
    let Some(parse) = &m.parse else { return false };
    match parse.bind(py).call1((PyBytes::new(py, bytes),)) {
        Ok(o) => {
            values[ix] = Val::Py(o.unbind());
            true
        }
        Err(_) => false,
    }
}

/// In the extensions of a loop's answer: pydantic refused the body, here are the arguments back.
struct Refused(std::sync::Mutex<Option<Vec<Val>>>);

/// A ProxyStream's response is known once an upstream answered: wait for it.
async fn settle(r: Resp) -> Resp {
    let Some(d) = r.extensions().get::<Arc<stream::Deferred>>().cloned() else { return r };
    let rx = d.0.lock().unwrap().take();
    match rx {
        Some(rx) => rx.await.unwrap_or_else(|_| json_error(StatusCode::BAD_GATEWAY, "upstream unavailable")),
        None => r,
    }
}

#[derive(Clone, Copy, PartialEq)]
enum SyncMode {
    /// run `def` handlers on the tokio worker thread (fastest; a slow handler stalls that thread)
    Inline,
    /// tell tokio first, so the worker's other connections move to another thread meanwhile
    BlockInPlace,
    /// in place while the handler is fast, else BlockInPlace (see stall.rs)
    Auto,
}

static SYNC_MODE: std::sync::LazyLock<SyncMode> = std::sync::LazyLock::new(|| {
    match std::env::var("SALAMA_SYNC_MODE").as_deref() {
        Ok("inline") => SyncMode::Inline,
        Ok("block") => SyncMode::BlockInPlace,
        _ => SyncMode::Auto,
    }
});

/// Does this JSON only have numbers that pydantic and Rust read alike? Not so for NaN and Infinity,
/// exponents (1e400), -0 and integers past 64 bits: pydantic takes them, Rust answers 422 or makes
/// a float of them. A wrong "no" is harmless: the body then goes the slower way.
fn plain_numbers(text: &[u8]) -> bool {
    let (mut i, mut digits) = (0, 0);
    while i < text.len() {
        let c = text[i];
        i += 1;
        if c.is_ascii_digit() {
            digits += 1;
            if digits > 18 {
                return false;
            }
            continue;
        }
        match c {
            b'"' => loop {
                // to the end of the string
                match memchr::memchr2(b'"', b'\\', &text[i..]) {
                    Some(n) if text[i + n] == b'"' => {
                        i += n + 1;
                        break;
                    }
                    Some(n) => i = (i + n + 2).min(text.len()),
                    None => return false, // not JSON
                }
            },
            b'N' | b'I' | b'E' => return false,
            b'e' if digits > 0 => return false,
            b'-' if text.get(i) == Some(&b'0') => return false,
            _ => {}
        }
        digits = 0;
    }
    true
}

/// An exception from a handler: `HTTPException` becomes its response, anything else a logged 500.
fn error_response(py: Python<'_>, e: PyErr) -> Resp {
    if let Ok(as_response) = e.value(py).getattr("_salama_as_response") {
        match as_response.call0().and_then(|r| encode_response(&r)) {
            Ok(r) => return r,
            Err(e2) => e2.print(py),
        }
    } else {
        e.print(py);
    }
    json_error(StatusCode::INTERNAL_SERVER_ERROR, "Internal Server Error")
}

// ------------------------------------------------------------- static files

/// Where the JSON is wrong, in bytes from the start.
fn json_error_at(text: &[u8], e: &serde_json::Error) -> usize {
    if e.is_eof() {
        return text.len();
    }
    let lines: usize = text.split_inclusive(|b| *b == b'\n').take(e.line().saturating_sub(1)).map(<[u8]>::len).sum();
    (lines + e.column().saturating_sub(1)).min(text.len())
}

/// The name in the function: a second parameter called `item`, of a dependency, is `item:2` in the plan. FastAPI
/// counts these names, not the aliases, to see whether the body is one parameter or several.
fn own_name(p: &Param) -> &str {
    p.name.split(':').next().unwrap_or("")
}

/// A static file or a redirect to the path with or without the last `/`; else Err: the methods this path has.
async fn not_found(app: &App, req: &Request<Incoming>) -> Result<Resp, Option<String>> {
    if !app.statics.is_empty() && (req.method() == Method::GET || req.method() == Method::HEAD) {
        if let Some(r) = serve_static(app, req).await {
            return Ok(r);
        }
    }
    let path = req.uri().path();
    let mut allow: Vec<&str> = app
        .routers
        .iter()
        .filter(|(m, r)| **m != *ws::WS_METHOD && r.at(path).is_ok())
        .map(|(m, _)| m.as_str())
        .collect();
    if !allow.is_empty() {
        allow.sort_unstable();
        return Err(Some(allow.join(", ")));
    }
    // `/items` <-> `/items/`, like FastAPI. Not for `//host...`: a browser would leave the site.
    if path.len() > 1 && !path.starts_with("//") && !path.contains('\\') {
        let other = match path.strip_suffix('/') {
            Some(p) => p.to_owned(),
            None => format!("{path}/"),
        };
        if app.routers.iter().any(|(m, r)| *m != *ws::WS_METHOD && r.at(&other).is_ok()) {
            let root = root_of(req);
            let to = match req.uri().query() {
                Some(q) => format!("{root}{other}?{q}"),
                None => format!("{root}{other}"),
            };
            if let Ok(v) = HeaderValue::from_str(&to) {
                let mut r = respond(StatusCode::TEMPORARY_REDIRECT, "text/plain; charset=utf-8", Bytes::new());
                r.headers_mut().insert(hyper::header::LOCATION, v);
                return Ok(r);
            }
        }
    }
    serve_frontend(app, req).await
}

/// Percent-decoding for URL paths ('+' stays '+').
fn path_decode(s: &str) -> String {
    percent_decode(&s.replace('+', "%2B"))
}

fn content_type_for(path: &std::path::Path) -> &'static str {
    let ext = path.extension().and_then(|e| e.to_str()).unwrap_or("").to_ascii_lowercase();
    match ext.as_str() {
        "html" | "htm" => "text/html; charset=utf-8",
        "css" => "text/css; charset=utf-8",
        "js" | "mjs" => "text/javascript; charset=utf-8",
        "json" | "map" => "application/json",
        "txt" => "text/plain; charset=utf-8",
        "xml" => "application/xml",
        "svg" => "image/svg+xml",
        "png" => "image/png",
        "jpg" | "jpeg" => "image/jpeg",
        "gif" => "image/gif",
        "webp" => "image/webp",
        "avif" => "image/avif",
        "ico" => "image/x-icon",
        "woff2" => "font/woff2",
        "woff" => "font/woff",
        "ttf" => "font/ttf",
        "otf" => "font/otf",
        "wasm" => "application/wasm",
        "mp4" => "video/mp4",
        "webm" => "video/webm",
        "mp3" => "audio/mpeg",
        "pdf" => "application/pdf",
        _ => "application/octet-stream",
    }
}

async fn serve_static(app: &App, req: &Request<Incoming>) -> Option<Resp> {
    let path = req.uri().path();
    let mut missing = None;
    for m in app.statics.iter().filter(|m| m.frontend.is_none()) {
        let Some(rest) = path.strip_prefix(m.prefix.as_str()) else { continue };
        if !(m.prefix.ends_with('/') || rest.is_empty() || rest.starts_with('/')) {
            continue; // "/static" must not match "/staticfoo"
        }
        // Only plain path segments: no "..", no drive letters / streams (':'), no backslashes.
        let rel = path_decode(rest);
        let mut clean = std::path::PathBuf::new();
        for part in rel.split('/') {
            if part.is_empty() || part == "." {
                continue;
            }
            if part == ".." || part.contains(['\\', ':', '\0']) {
                return Some(json_error(StatusCode::NOT_FOUND, "Not Found"));
            }
            // hidden files (.env, .git/...) are never served, except /.well-known/
            // and no names that Windows silently changes ("index.html." / "index.html ")
            if (part.starts_with('.') && part != ".well-known") || part.ends_with(['.', ' ']) {
                return Some(json_error(StatusCode::NOT_FOUND, "Not Found"));
            }
            clean.push(part);
        }
        let key = clean.to_string_lossy().into_owned();
        let Some(f) = m.lookup(&key, &clean) else {
            if m.not_found && missing.is_none() {
                missing = m.lookup("404.html", std::path::Path::new("404.html"));
            }
            continue;
        };
        let Some(r) = send_file(&f, req).await else { continue };
        return Some(r);
    }
    let page = missing?;
    let mut r = send_file(&page, req).await?;
    if r.status() == StatusCode::OK {
        *r.status_mut() = StatusCode::NOT_FOUND;
    }
    Some(r)
}

/// Does a browser ask for a page (not a script, an image or an API answer)?
fn wants_page(h: &HeaderMap) -> bool {
    h.get_all(hyper::header::ACCEPT).iter().filter_map(|v| v.to_str().ok()).flat_map(|v| v.split(',')).any(|item| {
        let mut parts = item.split(';').map(str::trim);
        let kind = parts.next().unwrap_or("");
        (kind.eq_ignore_ascii_case("text/html") || kind.eq_ignore_ascii_case("application/xhtml+xml"))
            && !parts.any(|p| p.split_once('=').is_some_and(|(k, q)| k.trim() == "q" && q.trim().parse::<f32>().ok() == Some(0.0)))
    })
}

/// `app.frontend()`: after everything else. The longest prefix that fits decides; Err: the methods of an existing file.
async fn serve_frontend(app: &App, req: &Request<Incoming>) -> Result<Resp, Option<String>> {
    let path = req.uri().path();
    let best = app
        .statics
        .iter()
        .filter(|m| m.frontend.is_some())
        .filter_map(|m| {
            let rest = path.strip_prefix(m.prefix.as_str())?;
            (m.prefix.ends_with('/') || rest.is_empty() || rest.starts_with('/')).then_some((m, rest))
        })
        .max_by_key(|(m, _)| m.prefix.len());
    let Some((m, rest)) = best else { return Err(None) };
    let rel = path_decode(rest);
    // the same names as in serve_static are never looked up
    let safe = |p: &&str| {
        !(p.contains(['\\', ':', '\0']) || (p.starts_with('.') && *p != ".well-known") || p.ends_with(['.', ' ']))
    };
    let parts: Vec<&str> = rel.split('/').filter(|p| !p.is_empty()).collect();
    let file = if parts.iter().all(|p| safe(&p)) {
        let clean: std::path::PathBuf = parts.iter().collect();
        m.lookup(&clean.to_string_lossy(), &clean).map(|f| (f, clean))
    } else {
        None
    };
    if req.method() != Method::GET && req.method() != Method::HEAD {
        return Err(file.map(|_| "GET, HEAD".to_owned()));
    }
    if let Some((f, clean)) = file {
        // the index of a folder: relative links in it need the last `/` (not for `//host`: a browser would leave the site)
        if !path.ends_with('/') && !path.starts_with("//") && f.path != m.dir.join(&clean) {
            let query = req.uri().query().map(|q| format!("?{q}")).unwrap_or_default();
            if let Ok(v) = HeaderValue::from_str(&format!("{}{path}/{query}", root_of(req))) {
                let mut r = respond(StatusCode::TEMPORARY_REDIRECT, "text/plain; charset=utf-8", Bytes::new());
                r.headers_mut().insert(hyper::header::LOCATION, v);
                return Ok(r);
            }
        }
        return send_file(&f, req).await.ok_or(None);
    }
    let fallback = m.frontend.as_deref().unwrap_or("");
    let page = |name: &str| m.lookup(name, std::path::Path::new(name));
    if matches!(fallback, "auto" | "404.html") {
        if let Some(f) = page("404.html") {
            let mut r = send_file(&f, req).await.ok_or(None)?;
            if r.status() == StatusCode::OK {
                *r.status_mut() = StatusCode::NOT_FOUND;
            }
            return Ok(r);
        }
    }
    if matches!(fallback, "auto" | "index.html") && wants_page(req.headers()) {
        if let Some(f) = page("index.html") {
            return send_file(&f, req).await.ok_or(None);
        }
    }
    Err(None)
}

/// The answer with a file: 304 when the client has it already.
async fn send_file(f: &CachedFile, req: &Request<Incoming>) -> Option<Resp> {
    let etag = f.etag.as_str();
    let secs = |t: std::time::SystemTime| t.duration_since(UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0);
    let not_modified = match req.headers().get(IF_NONE_MATCH).and_then(|v| v.to_str().ok()) {
        Some(v) => v.split(',').map(str::trim).any(|t| t == "*" || t.trim_start_matches("W/") == etag),
        None => {
            let since = req
                .headers()
                .get(IF_MODIFIED_SINCE)
                .and_then(|v| v.to_str().ok())
                .and_then(|v| httpdate::parse_http_date(v).ok());
            matches!((since, f.mtime), (Some(since), Some(mt)) if secs(mt) <= secs(since))
        }
    };
    let mut r = if not_modified {
        let mut r = Response::new(full(Bytes::new()));
        *r.status_mut() = StatusCode::NOT_MODIFIED;
        r
    } else {
        let head = req.method() == Method::HEAD;
        let body = if head || f.body.is_some() {
            full(if head { Bytes::new() } else { f.body.clone().unwrap_or_default() }) // cached: no disk access
        } else {
            // big file: streamed from disk in chunks, never loaded whole
            let file = tokio::fs::File::open(&f.path).await.ok()?;
            let len = file.metadata().await.ok()?.len();
            FileBody { file, left: len }.boxed_unsync()
        };
        let len = if head { Some(f.len) } else { hyper::body::Body::size_hint(&body).exact() };
        let mut r = Response::new(body);
        r.headers_mut().insert(CONTENT_TYPE, HeaderValue::from_static(f.content_type));
        if let Some(len) = len {
            r.headers_mut().insert(CONTENT_LENGTH, HeaderValue::from(len));
        }
        r
    };
    let h = r.headers_mut();
    if let Ok(v) = HeaderValue::from_str(etag) {
        h.insert(ETAG, v);
    }
    if let Some(v) = &f.last_modified {
        h.insert(LAST_MODIFIED, v.clone());
    }
    h.insert(CACHE_CONTROL, HeaderValue::from_static("no-cache"));
    Some(r)
}

// ------------------------------------------------------------------- gzip

fn accepts_gzip(h: &HeaderMap) -> bool {
    h.get_all(ACCEPT_ENCODING)
        .iter()
        .filter_map(|v| v.to_str().ok())
        .flat_map(|v| v.split(','))
        .any(|item| {
            let mut parts = item.split(';');
            let enc = parts.next().unwrap_or("").trim();
            (enc.eq_ignore_ascii_case("gzip") || enc == "*")
                && !parts.any(|p| {
                    let p = p.trim().replace(' ', "");
                    p.strip_prefix("q=").and_then(|q| q.parse::<f32>().ok()) == Some(0.0)
                })
        })
}

fn is_compressible(ctype: &str) -> bool {
    let c = ctype.split(';').next().unwrap_or("").trim();
    c.starts_with("text/")
        || matches!(
            c,
            "application/json" | "application/javascript" | "application/xml" | "image/svg+xml" | "application/wasm"
        )
        || c.ends_with("+json")
        || c.ends_with("+xml")
}

async fn gzip_response(resp: Resp, g: &Gzip) -> Resp {
    let compressible = resp.headers().get(CONTENT_TYPE).and_then(|v| v.to_str().ok()).is_some_and(is_compressible);
    if !compressible || resp.headers().contains_key(CONTENT_ENCODING) {
        return resp;
    }
    let (mut parts, body) = resp.into_parts();
    let hint = hyper::body::Body::size_hint(&body);
    if hint.upper().is_none_or(|n| n > GZIP_MAX as u64) {
        // streamed or too big to compress on the request thread: send as is
        parts.headers.append(VARY, HeaderValue::from_static("Accept-Encoding"));
        return Response::from_parts(parts, body);
    }
    let bytes = body.collect().await.map(|c| c.to_bytes()).unwrap_or_default();
    if bytes.len() < g.min_size || bytes.len() > GZIP_MAX {
        // the answer depends on Accept-Encoding for this content type: tell shared caches
        parts.headers.append(VARY, HeaderValue::from_static("Accept-Encoding"));
        return Response::from_parts(parts, full(bytes));
    }
    let mut enc = flate2::write::GzEncoder::new(Vec::with_capacity(bytes.len() / 3 + 64), flate2::Compression::new(g.level));
    let out = match enc.write_all(&bytes).and_then(|_| enc.finish()) {
        Ok(out) => out,
        Err(_) => return Response::from_parts(parts, full(bytes)),
    };
    let h = &mut parts.headers;
    h.insert(CONTENT_ENCODING, HeaderValue::from_static("gzip"));
    h.append(VARY, HeaderValue::from_static("Accept-Encoding"));
    h.remove(CONTENT_LENGTH);
    if let Some(et) = h.get(ETAG).and_then(|v| v.to_str().ok()).filter(|e| !e.starts_with("W/")).map(str::to_owned) {
        if let Ok(v) = HeaderValue::from_str(&format!("W/{et}")) {
            h.insert(ETAG, v);
        }
    }
    Response::from_parts(parts, full(Bytes::from(out)))
}

/// TrustedHostMiddleware and HTTPSRedirectMiddleware: before everything else.
struct Guard {
    hosts: Option<Vec<String>>,
    www: bool,
    https: bool,
}

/// "Example.com:80" -> ("example.com", Some("80")); None when it is not a host.
fn split_host(host: &str) -> Option<(String, Option<&str>)> {
    let end = if host.starts_with('[') { host.find(']')? + 1 } else { host.find(':').unwrap_or(host.len()) };
    let (name, rest) = host.split_at(end);
    let port = match rest.strip_prefix(':') {
        Some(p) if p.bytes().all(|b| b.is_ascii_digit()) => Some(p).filter(|p| !p.is_empty()),
        None if rest.is_empty() => None,
        _ => return None,
    };
    let ok = match name.strip_prefix('[') {
        Some(v6) => v6.trim_end_matches(']').parse::<std::net::Ipv6Addr>().is_ok(),
        None => !name.is_empty() && name.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'.' | b'_')),
    };
    ok.then(|| (name.to_ascii_lowercase(), port))
}

impl Guard {
    /// The answer for a request that must not go on.
    fn refuse(&self, app: &App, req: &Request<Incoming>) -> Option<Resp> {
        let bad = || Some(respond(StatusCode::BAD_REQUEST, "text/plain; charset=utf-8", "Invalid host header"));
        let mut given = req.headers().get_all(hyper::header::HOST).iter();
        let (Some(host), None) = (given.next().and_then(|v| v.to_str().ok()), given.next()) else {
            return bad();
        };
        let Some((name, port)) = split_host(host) else {
            return bad();
        };
        let peer = req.extensions().get::<Peer>().map_or_else(|| SocketAddr::from(([127, 0, 0, 1], 0)), |p| p.0);
        let proto: Vec<(String, String)> = req
            .headers()
            .get_all("x-forwarded-proto")
            .iter()
            .filter_map(|v| Some(("x-forwarded-proto".to_owned(), v.to_str().ok()?.to_owned())))
            .collect();
        let secure = app.proxies.secure(peer, &proto);
        let ws = req.headers().get(UPGRADE).is_some_and(|v| v.as_bytes().eq_ignore_ascii_case(b"websocket"));
        let go = |secure: bool, host: &str| {
            let scheme = if ws { "ws" } else { "http" };
            let query = req.uri().query().map(|q| format!("?{q}")).unwrap_or_default();
            let url = format!("{scheme}{}://{host}{}{}{query}", if secure { "s" } else { "" }, root_of(req), req.uri().path());
            let mut r = Response::new(full(Bytes::new()));
            *r.status_mut() = StatusCode::TEMPORARY_REDIRECT;
            r.headers_mut().insert(hyper::header::LOCATION, HeaderValue::from_str(&url).ok()?);
            Some(r)
        };
        if let Some(hosts) = &self.hosts {
            if !hosts.iter().any(|h| *h == name || h.strip_prefix('*').is_some_and(|end| name.ends_with(end))) {
                return if self.www && hosts.iter().any(|h| h.strip_prefix("www.") == Some(&name)) {
                    go(secure, &format!("www.{host}")).or_else(bad)
                } else {
                    bad()
                };
            }
        }
        if self.https && !secure {
            return go(true, if matches!(port, Some("80" | "443")) { &name } else { host }).or_else(bad);
        }
        None
    }
}

/// Outermost layer: the guard, CORS, then gzip when the client accepts it.
async fn handle_top(app: Arc<App>, mut req: Request<Incoming>) -> Result<Resp, Infallible> {
    if let Some(r) = app.guard.as_ref().and_then(|g| g.refuse(&app, &req)) {
        if !hyper::body::Body::is_end_stream(req.body()) {
            discard(req.into_body());
        }
        return Ok(r);
    }
    // HEAD on a GET route: run it as GET and drop the body (like FastAPI/Starlette)
    let path = req.uri().path();
    let own = || app.routers.get(&Method::GET).and_then(|r| r.at(path).ok()).map(|m| *m.value);
    if req.method() == Method::HEAD
        && !app.routers.contains_key(&Method::HEAD)
        && (app.mounts.is_empty() || mount_of(&app, path, own()).is_none())
    {
        *req.method_mut() = Method::GET;
        let resp = Box::pin(handle_top(app, req)).await?;
        let (mut parts, body) = resp.into_parts();
        let hint = hyper::body::Body::size_hint(&body);
        let len = match (hint.exact(), hint.upper()) {
            (Some(n), _) => Some(n as usize), // a streamed file is not read just to count it
            (None, None) => None,             // a stream (maybe endless): no length
            _ => Some(body.collect().await.map(|c| c.to_bytes().len()).unwrap_or(0)),
        };
        if let (Some(len), false) = (len, parts.headers.contains_key(CONTENT_LENGTH)) {
            parts.headers.insert(CONTENT_LENGTH, HeaderValue::from(len));
        }
        return Ok(Response::from_parts(parts, full(Bytes::new())));
    }
    if root_of(&req).is_empty() {
        if let Some(m) = images::mount_for(req.uri().path()) {
            return Ok(images::handle(m, req).await);
        }
    }
    let gzip = app.gzip.is_some() && accepts_gzip(req.headers());
    if let Some(ix) = cache_route(&app, &req) {
        return Ok(handle_cached(app, req, gzip, ix).await);
    }
    let resp = handle_with_cors(app.clone(), req).await?;
    Ok(match (&app.gzip, gzip) {
        (Some(g), true) => gzip_response(resp, g).await,
        _ => resp,
    })
}

fn build_args<'py>(
    py: Python<'py>,
    route: &Route,
    values: &[Val],
    req: Option<&Arc<ReqData>>,
) -> PyResult<Vec<Bound<'py, PyAny>>> {
    build_args_for(py, route, values, req, None)
}

/// `request`: the Request object, if there is one already.
fn build_args_for<'py>(
    py: Python<'py>,
    route: &Route,
    values: &[Val],
    req: Option<&Arc<ReqData>>,
    mut request: Option<Py<PyRequest>>,
) -> PyResult<Vec<Bound<'py, PyAny>>> {
    let mut args: Vec<Bound<'py, PyAny>> = Vec::with_capacity(route.params.len());
    for (p, v) in route.params.iter().zip(values) {
        match v {
            Val::Request => {
                let r = match &request {
                    Some(r) => r.clone_ref(py),
                    None => request.insert(Py::new(py, PyRequest::new(req.unwrap().clone()))?).clone_ref(py),
                };
                args.push(r.into_bound(py).into_any())
            }
            Val::Part(part) => args.push(form::to_py(py, &p.kind, part)?),
            Val::Parts(parts) => {
                let l = PyList::empty(py);
                for part in parts {
                    l.append(form::to_py(py, &p.kind, part)?)?;
                }
                args.push(l.into_any());
            }
            Val::Form(f) => {
                if let Kind::FormAll(class) = &p.kind {
                    args.push(form::all_to_py(py, class.bind(py), f)?);
                }
            }
            Val::Raw(_) => return Err(PyRuntimeError::new_err("the body was not parsed")),
            Val::Py(o) => args.push(o.bind(py).clone()),
            Val::Json(j) => args.push(typed_to_py(py, &p.kind, j)?),
            Val::Invalid => args.push(py.import("salama")?.getattr("_INVALID")?),
            Val::Missing => match &p.default {
                Some(d) => args.push(d.bind(py).clone()),
                None => args.push(py.None().into_bound(py)),
            },
        }
    }
    Ok(args)
}

/// handler(name=value, ...) without building a dict.
fn call_named<'py>(py: Python<'py>, route: &Route, args: &[Bound<'py, PyAny>]) -> PyResult<Bound<'py, PyAny>> {
    if args.len() != route.params.len() {
        return Err(PyRuntimeError::new_err("wrong number of arguments"));
    }
    // SAFETY: Bound is a transparent PyObject*; as many values as names; both live during the call
    unsafe {
        let ptr = pyo3::ffi::PyObject_Vectorcall(
            route.handler.as_ptr(),
            args.as_ptr().cast::<*mut pyo3::ffi::PyObject>(),
            0,
            if args.is_empty() { std::ptr::null_mut() } else { route.kwnames.as_ptr() },
        );
        Bound::from_owned_ptr_or_err(py, ptr)
    }
}

fn encode_result(out: &Bound<'_, PyAny>) -> PyResult<Resp> {
    if let Ok(s) = out.cast::<PyString>() {
        return Ok(respond(StatusCode::OK, "text/plain; charset=utf-8", s.to_str()?.to_owned()));
    }
    if let Ok(b) = out.cast::<PyBytes>() {
        return Ok(respond(StatusCode::OK, "application/octet-stream", b.as_bytes().to_vec()));
    }
    if !(out.is_instance_of::<PyDict>() || out.is_instance_of::<PyList>()) {
        if out.hasattr("__salama_stream__")? {
            return stream::encode_streaming(out);
        }
        if out.hasattr("__salama_proxy__")? {
            return stream::encode_proxy(out);
        }
        if out.hasattr("__salama_response__")? {
            return encode_response(out);
        }
    }
    let mut buf = Vec::with_capacity(128);
    write_json(out, &mut buf, 0)?;
    Ok(respond(StatusCode::OK, "application/json", buf))
}

/// Response.set_cookie(): one Set-Cookie header each.
fn cookies_of(out: &Bound<'_, PyAny>) -> PyResult<Vec<HeaderValue>> {
    let cookies = out.getattr("_cookies").and_then(|c| c.extract::<Vec<String>>().map_err(Into::into)).unwrap_or_default();
    cookies.iter().map(|c| HeaderValue::from_str(c).map_err(|e| PyValueError::new_err(e.to_string()))).collect()
}

/// The content-type of a media type: text is always UTF-8 here.
#[pyfunction]
fn with_charset(media_type: String) -> String {
    if media_type.starts_with("text/") && !media_type.contains("charset") && media_type != "text/event-stream" {
        return media_type + "; charset=utf-8";
    }
    media_type
}

/// salama.Response: status_code, headers, body (bytes/str) or content (JSON), media_type.
fn encode_response(out: &Bound<'_, PyAny>) -> PyResult<Resp> {
    let (r, bytes) = encode_parts(out)?;
    if let Ok(tasks) = out.getattr("background") {
        if !tasks.is_none() {
            tasks.call_method0("_start")?;
        }
    }
    Ok(r.map(|()| full(bytes)))
}

/// (status, [(name, value)], body) of a salama.Response as it would be sent, for ASGI middleware.
#[pyfunction]
#[allow(clippy::type_complexity)]
fn response_parts<'py>(out: &Bound<'py, PyAny>) -> PyResult<(u16, Vec<(Bound<'py, PyBytes>, Bound<'py, PyBytes>)>, Bound<'py, PyBytes>)> {
    let py = out.py();
    let (r, bytes) = encode_parts(out)?;
    let mut headers: Vec<_> =
        r.headers().iter().map(|(k, v)| (PyBytes::new(py, k.as_str().as_bytes()), PyBytes::new(py, v.as_bytes()))).collect();
    let status = r.status().as_u16();
    if !r.headers().contains_key("content-length") && status != 204 && status != 304 {
        headers.push((PyBytes::new(py, b"content-length"), PyBytes::new(py, bytes.len().to_string().as_bytes())));
    }
    Ok((status, headers, PyBytes::new(py, &bytes)))
}

fn encode_parts(out: &Bound<'_, PyAny>) -> PyResult<(Response<()>, Vec<u8>)> {
    let status = StatusCode::from_u16(out.getattr("status_code")?.extract()?)
        .map_err(|e| PyValueError::new_err(e.to_string()))?;
    let body = out.getattr("_body")?; // `body` is a property: it encodes the content
    let (bytes, default_type): (Vec<u8>, &'static str) = if !body.is_none() {
        if let Ok(b) = body.cast::<PyBytes>() {
            (b.as_bytes().to_vec(), "application/octet-stream")
        } else {
            (body.str()?.to_str()?.as_bytes().to_vec(), "text/plain; charset=utf-8")
        }
    } else {
        let content = out.getattr("content")?;
        if let Ok(s) = content.cast::<PyString>() {
            (s.to_str()?.as_bytes().to_vec(), "text/plain; charset=utf-8")
        } else if content.is_none() && (status == StatusCode::NO_CONTENT || status == StatusCode::NOT_MODIFIED) {
            (Vec::new(), "text/plain; charset=utf-8")
        } else {
            let mut buf = Vec::with_capacity(128);
            write_json(&content, &mut buf, 0)?;
            (buf, "application/json")
        }
    };
    let mut r = Response::new(());
    *r.status_mut() = status;
    r.headers_mut().insert(CONTENT_TYPE, HeaderValue::from_static(default_type));
    let media_type = out.getattr("media_type")?;
    if !media_type.is_none() {
        let mt: String = media_type.extract()?;
        r.headers_mut().insert(
            CONTENT_TYPE,
            HeaderValue::from_str(&with_charset(mt)).map_err(|e| PyValueError::new_err(e.to_string()))?,
        );
    }
    if media_type.is_none() && bytes.is_empty() {
        r.headers_mut().remove(CONTENT_TYPE); // a redirect, a 204: there is nothing to describe
    }
    let headers = out.getattr("headers")?;
    if let Ok(h) = headers.cast::<PyDict>() {
        for (k, v) in h.iter() {
            let name = HeaderName::from_bytes(k.str()?.to_str()?.as_bytes())
                .map_err(|e| PyValueError::new_err(e.to_string()))?;
            let value = HeaderValue::from_str(v.str()?.to_str()?)
                .map_err(|e| PyValueError::new_err(e.to_string()))?;
            r.headers_mut().insert(name, value);
        }
    }
    for v in cookies_of(out)? {
        r.headers_mut().append(SET_COOKIE, v);
    }
    Ok((r, bytes))
}

/// Called by asyncio (task.add_done_callback) on the loop thread when an async
/// handler finishes: encodes the result and wakes the waiting Rust request.
#[pyclass(frozen)]
struct Responder {
    tx: std::sync::Mutex<Option<tokio::sync::oneshot::Sender<Resp>>>,
}

/// A validated request for an `async def` handler.
struct Job {
    app: Arc<App>,
    route_ix: usize,
    values: Vec<Val>,
    req: Option<Arc<ReqData>>,
    tx: tokio::sync::oneshot::Sender<Resp>,
}

/// Hands requests from the Rust threads to one event loop, which does all of the Python part: the
/// arguments, the call and the task. If the Rust threads did that, each request would wait for the
/// GIL that the loop holds (up to its switch interval, 5 ms), or fight with the loop for a CPU.
///
/// The loop is woken only when the queue goes from empty to non-empty: under load, one wake-up (a
/// system call) starts many requests.
#[pyclass(frozen)]
struct LoopQueue {
    jobs: std::sync::Mutex<std::collections::VecDeque<Job>>,
    scheduled: std::sync::atomic::AtomicBool,
    #[cfg_attr(unix, allow(dead_code))] // Unix wakes the loop through `pipe`
    event_loop: Py<PyAny>,
    /// start(coroutine, responder)
    start: Py<PyAny>,
    /// Unix: the loop watches the second one, so waking it needs no GIL.
    #[cfg(unix)]
    pipe: (std::os::unix::net::UnixStream, std::os::unix::net::UnixStream),
}

impl LoopQueue {
    fn push(slf: &Py<Self>, job: Job) {
        let q = slf.get();
        q.jobs.lock().unwrap().push_back(job);
        if !q.scheduled.swap(true, std::sync::atomic::Ordering::SeqCst) {
            #[cfg(unix)]
            {
                use std::io::Write;
                let _ = (&q.pipe.0).write(&[1]); // full: the loop has not read earlier bytes, so it wakes anyway
            }
            #[cfg(not(unix))]
            Python::attach(|py| {
                let woken = slf.bind(py).getattr("drain").and_then(|f| q.event_loop.bind(py).call_method1("call_soon_threadsafe", (f,)));
                if woken.is_err() {
                    // the loop is closed: dropping the jobs answers them with a 500
                    q.scheduled.store(false, std::sync::atomic::Ordering::SeqCst);
                    let jobs = std::mem::take(&mut *q.jobs.lock().unwrap());
                    drop(jobs);
                }
            });
        }
    }
}

#[pymethods]
impl LoopQueue {
    #[new]
    fn new(event_loop: Py<PyAny>, start: Py<PyAny>) -> PyResult<Self> {
        #[cfg(unix)]
        let pipe = {
            let pipe = std::os::unix::net::UnixStream::pair()?;
            pipe.0.set_nonblocking(true)?;
            pipe.1.set_nonblocking(true)?;
            pipe
        };
        Ok(LoopQueue {
            jobs: Default::default(),
            scheduled: false.into(),
            event_loop,
            start,
            #[cfg(unix)]
            pipe,
        })
    }

    /// What the loop must watch to be woken; None where event loops cannot (Windows).
    fn fileno(&self) -> Option<i32> {
        #[cfg(unix)]
        return Some(std::os::fd::AsRawFd::as_raw_fd(&self.pipe.1));
        #[cfg(not(unix))]
        None
    }

    /// Runs on the loop's thread: start every waiting request.
    fn drain(&self, py: Python<'_>) {
        #[cfg(unix)]
        {
            use std::io::Read;
            let _ = (&self.pipe.1).read(&mut [0; 64]);
        }
        // before taking jobs: a later push() wakes the loop again
        self.scheduled.store(false, std::sync::atomic::Ordering::SeqCst);
        // One batch per wake-up, so that the loop also gets to its sockets and timers when requests
        // never stop coming. The lock is not held while Python runs.
        let jobs = std::mem::take(&mut *self.jobs.lock().unwrap());
        for Job { app, route_ix, mut values, req, tx } in jobs {
            let route = &app.routes[route_ix];
            if !parse_raw(py, route, &mut values) {
                let mut r = Resp::default();
                r.extensions_mut().insert(Arc::new(Refused(std::sync::Mutex::new(Some(values)))));
                let _ = tx.send(r);
                continue;
            }
            let coro = build_args(py, route, &values, req.as_ref()).and_then(|args| call_named(py, route, &args));
            let coro = match coro {
                Ok(c) => c,
                Err(e) => {
                    let _ = tx.send(error_response(py, e));
                    continue;
                }
            };
            let started = Py::new(py, Responder { tx: std::sync::Mutex::new(Some(tx)) })
                .and_then(|responder| self.start.bind(py).call1((coro, responder)));
            if let Err(e) = started {
                e.write_unraisable(py, None); // the responder is gone, so the client gets a 500
            }
        }
    }
}

#[pymethods]
impl Responder {
    fn __call__(&self, py: Python<'_>, task: &Bound<'_, PyAny>) {
        let resp = match task.call_method0("result").and_then(|out| encode_result(&out)) {
            Ok(r) => r,
            Err(e) => error_response(py, e),
        };
        if let Some(tx) = self.tx.lock().unwrap().take() {
            let _ = tx.send(resp);
        }
    }
}

enum Acceptor {
    Tokio(TcpListener),
    /// connections accepted by a blocking thread (see serve_loop)
    Thread(tokio::sync::mpsc::Receiver<std::io::Result<(std::net::TcpStream, SocketAddr)>>),
}

impl Acceptor {
    fn thread(l: std::net::TcpListener) -> std::io::Result<Acceptor> {
        l.set_nonblocking(false)?;
        let (tx, rx) = tokio::sync::mpsc::channel(256);
        std::thread::Builder::new().name("salama-accept".into()).spawn(move || loop {
            let r = l.accept().and_then(|(s, peer)| s.set_nonblocking(true).map(|_| (s, peer)));
            let failed = r.is_err();
            if tx.blocking_send(r).is_err() {
                return; // server stopped
            }
            if failed {
                std::thread::sleep(Duration::from_millis(50));
            }
        })?;
        Ok(Acceptor::Thread(rx))
    }

    async fn accept(&mut self) -> std::io::Result<(tokio::net::TcpStream, SocketAddr)> {
        match self {
            Acceptor::Tokio(l) => l.accept().await,
            Acceptor::Thread(rx) => match rx.recv().await {
                Some(r) => r.and_then(|(s, peer)| Ok((tokio::net::TcpStream::from_std(s)?, peer))),
                None => Err(std::io::Error::other("accept thread stopped")),
            },
        }
    }
}

async fn serve_loop(app: Arc<App>, addr: SocketAddr, inherited: Option<std::net::TcpListener>) -> std::io::Result<()> {
    let mut listener = match inherited {
        // Windows, several processes on one socket: registering the shared socket with the
        // async runtime in each process loses the read wake-up of some accepted connections
        // (seen as ~1 request in 1,600 hanging while workers start). A plain blocking accept in a
        // thread of its own avoids it.
        // (SALAMA_ACCEPT_THREAD=0 turns it off.)
        Some(l) if cfg!(windows) && std::env::var("SALAMA_ACCEPT_THREAD").as_deref() != Ok("0") => Acceptor::thread(l)?,
        // multi-process mode: every worker accepts on the same socket (made by the parent)
        Some(l) => Acceptor::Tokio(TcpListener::from_std(l)?),
        None => Acceptor::Tokio(TcpListener::bind(addr).await?),
    };
    let slots = Arc::new(tokio::sync::Semaphore::new(app.limits.max_connections));
    loop {
        // at most max_connections at once: further clients wait in the listen backlog
        let Ok(slot) = slots.clone().acquire_owned().await else { return Ok(()) };
        let (stream, peer) = match listener.accept().await {
            Ok(x) => x,
            Err(e) => {
                // out of file handles, connection reset before accept, ...: keep serving
                eprintln!("salama: accept failed: {e}");
                tokio::time::sleep(Duration::from_millis(50)).await;
                continue;
            }
        };
        let _ = stream.set_nodelay(true);
        let app = app.clone();
        tokio::spawn(async move {
            let _slot = slot;
            let timeout = app.limits.header_timeout;
            let svc = service_fn(move |mut req| {
                req.extensions_mut().insert(Peer(peer));
                handle_top(app.clone(), req)
            });
            let _ = http1::Builder::new()
                .keep_alive(true)
                .timer(hyper_util::rt::TokioTimer::new())
                // also closes idle keep-alive connections that send nothing for this long
                .header_read_timeout(timeout)
                .serve_connection(TokioIo::new(stream), svc)
                .with_upgrades()
                .await;
        });
    }
}

/// Stops a `serve()` running in another thread (salama.testclient).
#[pyclass(frozen)]
struct StopHandle(Arc<std::sync::atomic::AtomicBool>);

#[pymethods]
impl StopHandle {
    #[new]
    fn new() -> Self {
        StopHandle(Arc::new(std::sync::atomic::AtomicBool::new(false)))
    }
    fn stop(&self) {
        self.0.store(true, std::sync::atomic::Ordering::Relaxed);
    }
}

/// serve(app, routes, host, port, threads, loops, cors, fd, statics, gzip, limits)
#[pyfunction]
#[pyo3(signature = (py_app, routes, host = "127.0.0.1".to_string(), port = 8000, threads = 0, loops = Vec::new(), cors = None, fd = None, statics = Vec::new(), gzip = None, limits = (16 * 1024 * 1024, 30.0, 60.0, 10_000), trusted_proxies = Vec::new(), stop = None, user_routes = usize::MAX, mounts = None, guard = (None, true, false)))]
#[allow(clippy::too_many_arguments)]
fn serve(
    py: Python<'_>,
    py_app: Py<PyAny>,
    routes: &Bound<'_, PyList>,
    host: String,
    port: u16,
    threads: usize,
    loops: Vec<Py<LoopQueue>>,
    cors: Option<CorsSpec>,
    fd: Option<i64>,
    statics: Vec<StaticSpec>,
    gzip: Option<GzipSpec>,
    limits: LimitsSpec,
    trusted_proxies: Vec<String>,
    stop: Option<Py<StopHandle>>,
    user_routes: usize,
    mounts: Option<Bound<'_, PyList>>,
    guard: GuardSpec,
) -> PyResult<()> {
    let root_app = py_app.clone_ref(py);
    let mounts = mounts.unwrap_or_else(|| PyList::empty(py));
    let watch = stall::Watch::new();
    let app = Arc::new(build_app(
        &watch, routes, loops, cors, statics, gzip, limits, py_app, root_app, trusted_proxies, user_routes, &mounts, guard,
    )?);
    let stop = stop.map(|h| h.get().0.clone());
    let tick = Duration::from_millis(if stop.is_some() { 10 } else { 100 });
    // Takes ownership of an already listening socket (the caller must detach() it).
    let inherited = match fd {
        None => None,
        Some(fd) => {
            #[cfg(unix)]
            let l = unsafe { <std::net::TcpListener as std::os::fd::FromRawFd>::from_raw_fd(fd as i32) };
            #[cfg(windows)]
            let l = unsafe { <std::net::TcpListener as std::os::windows::io::FromRawSocket>::from_raw_socket(fd as u64) };
            l.set_nonblocking(true).map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
            Some(l)
        }
    };
    let addr: SocketAddr = format!("{host}:{port}")
        .parse()
        .map_err(|e: std::net::AddrParseError| PyValueError::new_err(e.to_string()))?;
    let mut rt = tokio::runtime::Builder::new_multi_thread();
    rt.enable_all();
    // Give every runtime thread a permanent Python thread state. Without this,
    // each request would create and destroy a thread state (PyGILState_Ensure /
    // Release), which dominated the cost per request in the first measurements.
    rt.on_thread_start(|| unsafe {
        pyo3::ffi::PyGILState_Ensure();
        pyo3::ffi::PyEval_SaveThread();
    });
    let threads = if threads > 0 { threads } else { std::thread::available_parallelism().map_or(1, |n| n.get()) };
    // one more in auto mode: the spare one, asleep until a handler is stuck
    let auto = *SYNC_MODE == SyncMode::Auto;
    rt.worker_threads(threads + auto as usize);
    let rt = rt.build().map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
    if auto {
        watch.start(rt.handle().clone()).map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
    }

    // Release the GIL while serving; wake up periodically so Ctrl+C reaches Python.
    // The runtime is also shut down here, without the GIL: its threads may be waiting to run
    // Python, and dropping it while holding the GIL would wait for them forever.
    py.detach(move || {
        let result = rt.block_on(async move {
            let server = tokio::spawn(serve_loop(app, addr, inherited));
            loop {
                tokio::time::sleep(tick).await;
                if stop.as_ref().is_some_and(|s| s.load(std::sync::atomic::Ordering::Relaxed)) {
                    server.abort();
                    return Ok(());
                }
                if server.is_finished() {
                    return match server.await {
                        Ok(Ok(())) => Ok(()),
                        Ok(Err(e)) => Err(PyRuntimeError::new_err(e.to_string())),
                        Err(e) => Err(PyRuntimeError::new_err(e.to_string())),
                    };
                }
                if let Err(e) = Python::attach(|py| py.check_signals()) {
                    server.abort();
                    return Err(e);
                }
            }
        });
        watch.stop();
        rt.shutdown_timeout(Duration::from_secs(5));
        result
    })
}

#[pymodule(gil_used = false)]
fn salama_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(serve, m)?)?;
    m.add_function(wrap_pyfunction!(response_parts, m)?)?;
    m.add_function(wrap_pyfunction!(with_charset, m)?)?;
    m.add_function(wrap_pyfunction!(cache_configure, m)?)?;
    m.add_function(wrap_pyfunction!(cache_invalidate, m)?)?;
    m.add_function(wrap_pyfunction!(cache_stats, m)?)?;
    m.add_function(wrap_pyfunction!(images::images_configure, m)?)?;
    m.add_function(wrap_pyfunction!(images::images_stats, m)?)?;
    m.add_function(wrap_pyfunction!(images::image_transform, m)?)?;
    m.add_function(wrap_pyfunction!(pg::pg_pool, m)?)?;
    m.add_class::<stream::StreamSink>()?;
    m.add_class::<ws::WsConn>()?;
    m.add_function(wrap_pyfunction!(ws::ws_publish, m)?)?;
    m.add_function(wrap_pyfunction!(ws::ws_topic_sizes, m)?)?;
    m.add_function(wrap_pyfunction!(ws::ws_stats, m)?)?;
    m.add_function(wrap_pyfunction!(pg::pg_query, m)?)?;
    m.add_function(wrap_pyfunction!(pg::pg_acquire, m)?)?;
    m.add_function(wrap_pyfunction!(pg::pg_release, m)?)?;
    m.add_class::<pg::PgConn>()?;
    m.add_class::<pg::PgPool>()?;
    m.add_class::<PyRequest>()?;
    m.add_class::<StopHandle>()?;
    m.add_class::<LoopQueue>()?;
    Ok(())
}
