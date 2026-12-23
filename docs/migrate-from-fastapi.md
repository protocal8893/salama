# Moving an app from FastAPI

[ภาษาไทย](migrate-from-fastapi.th.md)

Most FastAPI code runs unchanged once the imports change. This page lists what is the same, what
differs, and what is not there yet.

## 1. Change the imports

```python
# before
from fastapi import FastAPI, APIRouter, Depends, Header, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, HTMLResponse
app = FastAPI(title="Shop")

# after
from salama import Salama, APIRouter, Depends, Header, HTTPException, Path, Query, Request
from salama import JSONResponse, PlainTextResponse, HTMLResponse, Response
app = Salama(title="Shop")
```

Run with `salama run main:app` instead of `uvicorn main:app`.

## 2. What works the same

| FastAPI | salama |
|---|---|
| `@app.get / post / put / patch / delete` with `response_model=`, `status_code=`, `tags=` | same |
| `APIRouter(prefix=, tags=)` and `app.include_router(router)` | same |
| `raise HTTPException(404, "Not found", headers=...)` in handlers and dependencies | same response |
| path, query and header parameters from type hints, `Query()`, `Header()`, `Path()`, `Annotated[...]` | same |
| `Query(ge=1, le=100)`, `Field(ge=, gt=, le=, lt=, min_length=, max_length=)` | same, checked in Rust |
| `list[str]` query parameters (`?tag=a&tag=b`) with `Query()` | same |
| `datetime`, `date` (ISO 8601), `Enum`, `Literal[...]` | same, checked in Rust |
| Pydantic models (and dataclasses, TypedDict) as the JSON body | same |
| `422` errors with `loc` / `msg` / `type` | same format |
| `def` and `async def` handlers | same (see "threads" below) |
| `Depends(...)`, nested, with `yield`, cached per request | same |
| `Request` (`method`, `path`, `headers`, `query_params`, `path_params`, `body`, `json()`) | same names |
| `Response`, `JSONResponse`, `PlainTextResponse`, `HTMLResponse` with `status_code` and `headers` | same |
| `@app.middleware("http")` with `(request, call_next)` | same signature |
| `/docs` and `/openapi.json` | same |

## 3. What differs

- **CORS:** use `app.add_cors(allow_origins=[...], allow_credentials=True)` instead of
  `app.add_middleware(CORSMiddleware, ...)`. It runs in Rust and costs almost nothing.
- **Middleware does not wrap 404 and 422.** Rust answers unknown paths and invalid input before
  any Python runs, so a middleware never sees those responses. If a route is `async def`, every
  middleware must be `async def` too (salama tells you at startup).
- **Static files:** `app.mount_static("/", "web")` instead of
  `app.mount("/", StaticFiles(directory="web", html=True))`. Files are served from Rust with
  `ETag` / `Last-Modified` / `304`, only where no route matches. A relative folder is relative to
  the file that calls `mount_static`.
- **GZip:** `app.add_gzip(minimum_size=1000)` instead of `app.add_middleware(GZipMiddleware, ...)`.
  It runs in Rust (default compression level 6, FastAPI uses 9).
- **Startup and shutdown:** `Salama(lifespan=lifespan)` takes the same `asynccontextmanager` as
  FastAPI, but enters it once on *every* event loop (create one database pool per loop there; code
  after `yield` closes it). Also `@app.on_loop_startup`, `@app.on_loop_shutdown` (per loop) and
  `@app.on_shutdown` (once per process). They run on Ctrl+C and SIGTERM, in every worker.
  The port opens once the startup code has finished in every worker, so no request waits for it.
- **Sync handlers run on Rust threads**, not in a thread pool. While a `def` handler runs, the
  server moves that thread's other connections to another thread (tokio `block_in_place`), so a
  slow handler (`time.sleep`, a blocking client) does not hold up other requests. Measured: with
  8 requests sleeping in `def` handlers, a fast route still answers 18,000–26,000 req/s (about
  100 without this). `SALAMA_SYNC_MODE=inline` runs them on the thread directly (a few % faster for
  tiny handlers, but one slow handler stalls its thread). `async def` is still better for I/O.
- **Pydantic models are filled, not re-validated.** salama checks field types and the
  constraints `ge/gt/le/lt/min_length/max_length` in Rust, then builds the model with
  `model_construct`. `pattern=`, `@field_validator` and other custom validators are **not** run
  yet: check those in the handler for now.
- **Supported type hints:** `int`, `float`, `str`, `bool`, `list[...]`, `dict`, `Any`, `X | None`,
  `datetime`, `date`, `Enum` (str or int values), `Literal[...]`, and models. Others (`set`, `UUID`,
  `Decimal`, `time`) give a startup error naming the parameter; use `str` and convert in the handler.
- **`response_model` uses pydantic** to validate and filter the result (like FastAPI). Routes
  without it skip that step and encode the return value directly in Rust, which is faster.
- **Request limits are built in** (uvicorn has none for the body): `Salama(max_body_bytes=16 MB,
  header_timeout=30, body_timeout=60, max_connections=10_000)` are the defaults. A bigger body gets
  `413`; a client must send its headers within `header_timeout` seconds (this also closes idle
  keep-alive connections) and its body within `body_timeout` (else `408`). More than
  `max_connections` clients wait in the listen queue. At most 100 validation errors are reported.
- **`yield` dependencies see the handler's exception** (thrown in at the `yield`), like FastAPI, so
  `try: yield ... except: rollback()` works. Every cleanup runs even if one of them fails.
- **Big static files are streamed** from disk in 64 KiB chunks (files up to 2 MB are kept in
  memory); responses over 8 MB are not gzipped.
- **Windows, `workers=N`:** each worker accepts connections in a thread of its own; registering the
  shared socket with the async runtime lost some connections while workers started.
  `SALAMA_ACCEPT_THREAD=0` switches back.
- **Safer defaults:** `add_cors(allow_origins=["*"], allow_credentials=True)` is refused (any site
  could read logged-in answers). Static mounts never serve hidden files (`.env`, `.git/...`; only
  `/.well-known/` is allowed). `HEAD` works on every GET route.

## 4. Extra in salama: response cache

FastAPI has no built-in response cache. In salama add `cache=SECONDS` to a GET route:

```python
@app.get("/api/home", cache=30)
async def home(): ...

@app.get("/api/news", cache=60, vary=["Accept-Language"])   # one entry per language
async def news(accept_language: str = Header("en")): ...
```

- The finished response (after gzip) is kept in Rust, keyed by the decoded path + the query string
  as sent (`?a=1&b=2` and `?b=2&a=1` are two entries) + the request headers listed in `vary`. A repeat is answered without running Python at all, with
  `X-Cache: HIT`, `Age`, a strong `ETag` and `304` for `If-None-Match`. `HEAD` is answered from
  the GET entry.
- Stored only for status 200, without `Set-Cookie` and without `Cache-Control: no-store/private`.
- Requests with `Authorization`, `Proxy-Authorization` or `Cookie` skip the cache (their answer
  can be personal) unless that header is in `vary`. A cached route that reads another header
  (`x_api_key: str = Header()`) must list it in `vary`, and cannot take a `Request` parameter:
  salama refuses such a route at startup, because the cached answer would be served to everyone.
  Do not use middleware for access control on cached routes (a hit skips it; salama warns).
- After a write, drop stale entries: `app.cache.invalidate(path="/api/anime/1")` (every query of
  that path) or `app.cache.invalidate(prefix="/api/anime/")`; `app.cache.clear()`;
  `app.cache.stats()` gives hits, misses, entries, bytes.
- Limits: `Salama(cache_max_bytes=64 MB, cache_entry_max_bytes=1 MB)` (defaults) and 10,000
  entries; when full, the entries that expire soonest are dropped first (a tenth at a time).
- An `invalidate()` that happens while a miss of that path is running wins: the older answer is
  not stored.
- With `workers=N` each process has its own cache; `invalidate()` and `clear()` apply in the
  worker that runs them at once and are passed on to the other workers through the master process
  (they apply it a fraction of a millisecond later; no Redis or other service needed). The count
  they return is that worker's. Several machines behind a load balancer still need their own way
  to share invalidations (or short `cache=` times).
- Known limits: a cache hit skips Python middleware. Concurrent misses of one key are not
  merged (each runs the handler).

### Postgres driver in Rust (optional)

When the database cannot be reached (down, restarting, no free connection within 30 s) a query
raises `salama.DatabaseUnavailable`, an `HTTPException` that answers `503` with `Retry-After: 5`
(catch it to answer differently). A failed new connection is tried once more after 100 ms first.


`salama.Postgres` is a connection pool written in Rust (tokio-postgres), one per process, shared by
every thread and event loop; it also works in plain asyncio code and FastAPI. Its methods follow
asyncpg: `fetch` (list of dicts), `fetchrow`, `fetchval`, `execute` (rows changed), with `$1, $2`
placeholders and prepared statements cached per connection. `fetch_json` / `fetchrow_json` encode
the rows as JSON in Rust and return a `RawJSON` that salama writes into the response as is, alone
or nested (`{"items": await db.fetch_json(...)}`).

```python
db = Postgres("postgresql://user:pass@host/db", max_size=20)

@app.get("/api/genres")
async def genres():
    return await db.fetch_json("SELECT id, name FROM genres ORDER BY name")
```

Column types: bool, int2/4/8, float4/8, numeric (as float), text/varchar, timestamptz (UTC
datetimes, written as `...Z`), timestamp, date, json/jsonb, text[] and int[]; cast others in SQL.
Errors raise `RuntimeError` with the server message and SQLSTATE (e.g. `23505` for a unique
violation). `SALAMA_PG_THREADS` sets the driver's threads (default: half the CPUs).

## 5. Not available yet

HTTP/2, TLS (put a proxy such as nginx or Caddy in front), forms and file upload,
cookies helpers, background tasks, `TestClient`, router-level `dependencies=`.

## 6. Workers or threads?

| Python | Use | Why |
|---|---|---|
| 3.14 with the GIL | `--workers` = number of CPUs (the default) | one process can run Python on one thread at a time |
| 3.14t free-threaded | 1 worker, many threads (the default) | threads run Python in parallel, one process needs less memory |

In our measurements both setups reached similar speed; one process also needs less
memory than several. Database pools are per event loop, so with workers each process opens its own pool:
size the pool so that `workers x loops x pool size` stays under the database's connection limit.
