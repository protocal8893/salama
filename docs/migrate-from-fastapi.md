# Moving an app from FastAPI

[ภาษาไทย](migrate-from-fastapi.th.md)

Most FastAPI code runs unchanged once the imports change. This page lists what is the same, what
differs, and what is not there yet.

## 1. Change the imports

`salama migrate` does it for a whole project (new in 0.0.19):

```
salama migrate .            # shows the changes, and what to look at by hand
salama migrate . --write    # changes the files
```

It reads the files without running them, and changes only the imports and the name `FastAPI`. An import that salama has
nothing for stays as it is and is listed, and so are options, libraries and start commands that need a person. By hand:

```python
# before
from fastapi import FastAPI, APIRouter, Depends, Header, HTTPException, Path, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
app = FastAPI(title="Shop")

# after
from salama import Salama, APIRouter, Depends, Header, HTTPException, Path, Query, Request, status
from salama.middleware.cors import CORSMiddleware
from salama.responses import JSONResponse, RedirectResponse
app = Salama(title="Shop")
```

The modules have the same names: `salama.responses`, `.status`, `.exceptions`, `.testclient`, `.staticfiles`,
`.concurrency`, `.encoders`, `.security`, `.templating`, `.background`, `.middleware.cors`, `.middleware.gzip`, `.middleware.base`, `.middleware.sessions`, `.middleware.trustedhost`, `.middleware.httpsredirect`, `.requests`, `.routing`, `.sse`, `.types`. Names imported from
`starlette` are found in the same places. A whole example: [`tests/ported/shop`](https://github.com/protocal8893/salama/tree/main/tests/ported/shop)
is a FastAPI app that the tests run on salama with nothing changed but the imports.

Run with `salama run main:app` instead of `uvicorn main:app`.

## 2. What works the same

| FastAPI | salama |
|---|---|
| `@app.get / post / put / patch / delete / api_route` with `response_model=`, `status_code=`, `tags=`, `dependencies=`, `response_class=`, `responses=`, `response_model_exclude_none=`... | same |
| a `-> Model` return annotation filters and documents the response | same |
| `APIRouter(prefix=, tags=, dependencies=)` and `app.include_router(router, ...)` | same |
| `@app.exception_handler(MyError)`, also for `RequestValidationError` | same |
| `app.frontend("/", directory="dist")` for a built React or Vue app, also on a router | same, from Rust; see the notes below for `dependencies=` and middleware |
| `generate_unique_id_function=`, `operation_id=`, `fastapi.routing.APIRoute`, a loop over `app.routes` that sets `operation_id` | same, from `salama.routing` |
| `APIRouter(route_class=MyRoute)` with its own `get_route_handler()`, `router.routes`, `add_api_route`, `router.url_path_for` | same |
| a handler that yields: JSON lines, or events with `response_class=EventSourceResponse` and `ServerSentEvent` from `fastapi.sse` | same, from `salama.sse` |
| `StaticFiles(html=True)` with a `404.html`; a subclass with its own `get_response()` | same; only the subclass runs in Python |
| `response.body`, `await response(scope, receive, send)` in an ASGI middleware, `Request(scope)` | same; `Request(scope)` has no body |
| `app.mount("/admin", admin_app)`: another `Salama` app with its own middleware, exception handlers and `/admin/docs` | same; its `lifespan` does not run either, and salama says so at startup |
| `Jinja2Templates`, `TemplateResponse(request, "page.html", {...})`, `url_for` in templates (needs `jinja2`) | same |
| SQLAlchemy (`Session` from a `yield` dependency, rows with `from_attributes`), PyJWT | same: [`tests/ported_blog`](https://github.com/protocal8893/salama/tree/main/tests/ported_blog) is a FastAPI app with both |
| `BackgroundTask` as `background=` of a response | same |
| `BackgroundTasks`, a `response: Response` parameter, `response.set_cookie(...)` | same |
| a model for all query parameters, headers or cookies: `Annotated[Filters, Query()]` | same |
| `jsonable_encoder`, `default_response_class=`, `contact=`, `servers=`, `swagger_ui_parameters=`... of the app | same |
| `await request.json()`, `await request.body()`, `request.stream()`, `request.query_params.getlist()` | same; `await` may be left out |
| `Query / Header / Cookie / Body(alias=, pattern=, embed=...)`, `Depends()` without an argument | same |
| `fastapi.security` (OAuth2, Bearer, Basic, API keys), `Security(scopes=)`, `SecurityScopes` | same, from `salama.security`: see [security](security.md) |
| `Form()`, `File()`, `UploadFile`, form models, `await request.form()` | same, without `python-multipart`; uploads stay in memory, up to `max_body_bytes` (16 MB): see [forms](forms.md) |
| `/files/{name:path}`; `/items` redirects to `/items/` (and back) when only the other exists | same |
| `TestClient(app)` (needs `httpx`) and `app.dependency_overrides` | same, over a real local port |
| `raise HTTPException(404, "Not found", headers=...)` in handlers and dependencies | same response |
| path, query and header parameters from type hints, `Query()`, `Header()`, `Path()`, `Annotated[...]` | same |
| `Query(ge=1, le=100)`, `Field(ge=, gt=, le=, lt=, min_length=, max_length=)` | same, checked in Rust |
| `list[str]` query parameters (`?tag=a&tag=b`) with `Query()` | same |
| `datetime`, `date` (ISO 8601), `Enum`, `Literal[...]` | same, checked in Rust |
| `UUID`, `Decimal`, `set[...]`, `HttpUrl`, unions, `@field_validator`, `pattern=`, aliases, `model_config` | same, checked by pydantic |
| Pydantic models (and dataclasses, TypedDict) as the JSON body | same |
| `422` errors with `loc` / `msg` / `type` | same format |
| `def` and `async def` handlers | same (see "threads" below) |
| `Depends(...)`, nested, with `yield`, cached per request | same |
| `Request` (`method`, `path`, `headers`, `query_params`, `path_params`, `cookies`, `body`, `json()`) | same names |
| `request.url`, `base_url`, `client`, `state`, `app`, and `app.state`; also on `WebSocket` | same |
| `request.url_for("item", item_id=5)`, `app.url_path_for()`, `name=` of a route or of `mount()` | same; values are percent-encoded, so a link with a space or Thai text works |
| `TestClient.websocket_connect()`, `WebSocketException` | same |
| `Response`, `JSONResponse`, `PlainTextResponse`, `HTMLResponse` with `status_code` and `headers` | same |
| `@app.middleware("http")` with `(request, call_next)`, `BaseHTTPMiddleware` classes with `add_middleware` | same |
| ASGI middleware (`async def __call__(self, scope, receive, send)`), also around WebSockets; `request.scope` | same, with the limits in section 3 |
| `/docs` and `/openapi.json` | same |

## 3. What differs

- **CORS:** `app.add_middleware(CORSMiddleware, allow_origins=[...])` works, and so does the shorter
  `app.add_cors(allow_origins=[...], allow_credentials=True)`. Both run in Rust and cost almost nothing.
  `allow_origin_regex` is not supported.
- **ASGI middleware:** `app.add_middleware(SomeASGIMiddleware, option=...)` works, for classes of your own and of
  libraries (tried: Starlette's own, uvicorn's `ProxyHeadersMiddleware`, `SentryAsgiMiddleware`). salama has read,
  routed and validated the request before it runs, so:
  - what it puts in `scope["state"]`, `scope["user"]`, `scope["headers"]`... reaches `request`, but a `Header()`
    parameter of the handler keeps what the client sent
  - changing the path, the method or the body is an error (a 500 that says why), not ignored
  - it does not see `mount_static`, `frontend()`, answers from `cache=` or messages sent with `publish()`, and gets no
    `lifespan` messages
  - with it, `def` middleware must be `async def`
  - it costs Python time per request; for CORS, gzip, trusted hosts and HTTPS the classes in `salama.middleware` run in Rust
- **Async SQLAlchemy:** `create_async_engine` at the top of a module works as it is. A connection works only on the
  event loop that opened it, and on free-threaded Python (3.14t) salama has one loop per CPU core, so for such an
  app it uses one loop and says so at startup. To use every core, give each loop its own connections:
  `create_async_engine(URL, poolclass=PerLoopPool, pool_size=2, max_overflow=2)`, with
  `from salama.sqlalchemy import PerLoopPool`. The sizes count per loop: keep `loops x (pool_size + max_overflow)`
  under the database's connection limit. Other async clients (Redis, HTTP) made at the top of a module have the same
  limit, and salama does not notice them: make them in the lifespan, or run with `loops=1`.
- **Sessions:** `app.add_middleware(SessionMiddleware, secret_key=...)` gives `request.session`, without
  `itsdangerous`. The browser can read what is in the cookie, but not change it. After changing a value inside
  the session (`request.session["cart"].append(3)`) call `request.session.mark_modified()`. Any middleware can
  use it, whatever the order they were added in.
- **`TrustedHostMiddleware`, `HTTPSRedirectMiddleware`** run in Rust before everything else, so also for static
  files, cached answers and WebSockets. salama speaks http; https is known from the `X-Forwarded-Proto` of a
  proxy in `trusted_proxies`. If that proxy is not listed, `HTTPSRedirectMiddleware` redirects forever.
- **`def` routes run in threads**, up to 40 at a time per event loop when middleware or a dependency is
  `async def`. A `def` *dependency* of an `async def` route runs on the event loop, so one that waits (a
  database query) should be `async def`, or the route a `def`.
- **Middleware sees every answer but static files, redirects to `/items/`, `413` and cached answers;** those come
  from Rust alone. Unknown paths and invalid input also stay in Rust, without running any Python, when the app has
  no middleware and no exception handler for them. If a route is `async def`, every middleware must be
  `async def` too (salama tells you at startup).
- **Errors in two rounds:** what Rust checks (types, limits) is reported first; what only pydantic checks
  (`pattern=`, validators) once that is right. FastAPI lists both in one 422.
- **An unhandled error** gives `{"detail": "Internal Server Error"}`, not that text alone.
- **Frontend:** `app.frontend()` does not run `@app.middleware("http")` functions for its files, and salama refuses to start
  if the app or router has `dependencies=[...]`, because the files would be served without them (FastAPI runs them).
- **OpenAPI:** the operation ids are FastAPI's (`read_item_items__item_id__get`), so a client generated from the
  document keeps its names. Before 0.0.12 they were only the function name.
- **Static files:** `app.mount("/", StaticFiles(directory="web"))` works; `app.mount_static("/", "web")` is the
  same in one call. Files are served from Rust with
  `ETag` / `Last-Modified` / `304`, only where no route matches. A relative folder is relative to
  the file that calls `mount_static`.
- **GZip:** `app.add_middleware(GZipMiddleware, ...)` or `app.add_gzip(minimum_size=1000)`.
  It runs in Rust (default compression level 6, FastAPI uses 9).
- **Startup and shutdown:** `Salama(lifespan=lifespan)` takes the same `asynccontextmanager` as
  FastAPI, but enters it once on *every* event loop (create one database pool per loop there; code
  after `yield` closes it). Also `@app.on_loop_startup`, `@app.on_loop_shutdown` (per loop) and
  `@app.on_shutdown` (once per process). They run on Ctrl+C and SIGTERM, in every worker.
  The port opens once the startup code has finished in every worker, so no request waits for it.
- **Sync handlers run on Rust threads**, not in a thread pool. A `def` handler that is fast (under
  500 µs on average, 40 µs on Windows, and hardly waiting) runs directly on the thread that read the request. For any
  other, the server first moves that thread's connections to another thread (tokio `block_in_place`),
  so a slow handler (`time.sleep`, a blocking client) does not hold up other requests. salama measures
  each route and chooses by itself. When a handler that is usually fast blocks all the same, a
  watchdog notices within a few milliseconds and a spare thread takes over the other connections.
  `SALAMA_SYNC_MODE=block` always moves them, `inline` never does (one slow handler then stalls its
  thread). `async def` is still better for I/O.
- **Rust checks what it can, pydantic the rest.** Field types and `ge/gt/le/lt/min_length/max_length`
  are checked in Rust, which then fills the model without running pydantic. When a model has anything
  more (`@field_validator`, `pattern=`, aliases, `model_config`, a type such as `UUID`), pydantic
  validates the whole value instead, in Python: the same result as FastAPI, a little slower.
- **Rust is stricter about numbers in JSON:** `{"price": "9.99"}` or `{"quantity": 2.0}` for an `int` get
  `422`; pydantic would convert them. Send numbers as numbers.
- **`app.state` in a lifespan:** what the lifespan stores there (`app.state.pool = ...`), or yields as a dict
  (then in `request.state`), is kept per event loop, and a handler gets the one of its own loop. So a pool made
  in the lifespan works unchanged. Values you set elsewhere are shared by the whole process.
- **Behind a proxy**, `request.client` and the `https` of `request.url` come from `X-Forwarded-For` and
  `X-Forwarded-Proto`, but only when a trusted proxy sent them: by default one on the same machine, as in
  uvicorn. For a proxy elsewhere (Docker, a load balancer): `Salama(trusted_proxies=["172.16.0.0/12"])`.
  `"*"` trusts everyone: only for a server that clients cannot reach directly, because anyone can write
  these headers.
- **`request.url.path` is as it was sent:** `/a%20b`, where FastAPI gives `/a b`. Routes are matched the same
  way, so a check on the path in a middleware sees what the router sees.
- **`TestClient(app)` without `with` runs the lifespan too**, at its first request; in FastAPI only `with TestClient(app)` does.
- **A `str` returned from a handler is JSON**, `"hi"` in quotes, as in FastAPI. Up to salama 0.0.17 it was sent as
  text; for text, use `response_class=PlainTextResponse` (or `HTMLResponse`), or return `Response("hi")`.
- **In a `def` route**, an `async def` exception handler must not wait for anything.
- **`response_model` (or `-> Model`) uses pydantic** to validate and filter the result (like FastAPI).
  Routes without it skip that step and encode the return value directly in Rust, which is faster;
  `response_model=None` turns the filter off for a route with a `-> Model` annotation.
- **Request limits are built in** (uvicorn has none for the body): `Salama(max_body_bytes=16 MB,
  header_timeout=30, body_timeout=60, max_connections=10_000)` are the defaults. A bigger body gets
  `413`; a client must send its headers within `header_timeout` seconds (this also closes idle
  keep-alive connections) and its body within `body_timeout` (else `408`). More than
  `max_connections` clients wait in the listen queue. At most 100 validation errors are reported.
- **`yield` dependencies close once the answer is made**, so a `response_model` can still load relationships
  from the database session. A `StreamingResponse` is sent after that: open what the stream reads inside its generator.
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

HTTP/2 and TLS (put a proxy such as nginx or Caddy in front). Only a `Salama` app can be mounted, not an ASGI or WSGI app of another framework.

## 6. Workers or threads?

| Python | Use | Why |
|---|---|---|
| 3.12 to 3.14, with the GIL | `--workers` = number of CPUs (the default) | one process can run Python on one thread at a time. Each process has its own memory: a list or dict in your code is not shared, so keep data in a database |
| 3.14t free-threaded | 1 worker, many threads (the default) | threads run Python in parallel, one process needs less memory |

In our measurements both setups reached similar speed; one process also needs less
memory than several. Database pools are per event loop, so with workers each process opens its own pool:
size the pool so that `workers x loops x pool size` stays under the database's connection limit.
