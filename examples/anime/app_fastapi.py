"""The same anime site on FastAPI, for comparison (same routes.py, same SQL).

    uvicorn app_fastapi:app --port 8001 [--workers 4]
"""
from contextlib import asynccontextmanager
import os
import re
import time
from pathlib import Path

import fastapi
from fastapi import FastAPI
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles

import events
import routes
from db import DB


class SimpleCache:
    """Pure ASGI response cache: GET, status 200, no Set-Cookie / no-store, no Authorization/Cookie
    in the request; key = path + sorted query + gzip or not. One dict per process."""

    store: dict = {}
    hits = misses = 0

    def __init__(self, app, rules: dict[str, float]):
        self.app = app
        self.rules = [(re.compile("^" + re.sub(r"\{[^/]+\}", "[^/]+", p) + "$"), ttl) for p, ttl in rules.items()]

    @classmethod
    def invalidate(cls, path: str | None = None, prefix: str | None = None) -> int:
        gone = [k for k in cls.store if (path is not None and k[0] == path) or (prefix is not None and k[0].startswith(prefix))]
        for k in gone:
            del cls.store[k]
        return len(gone)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "GET":
            return await self.app(scope, receive, send)
        path = scope["path"]
        ttl = next((t for rx, t in self.rules if rx.match(path)), None)
        headers = dict(scope["headers"])
        if ttl is None or b"authorization" in headers or b"cookie" in headers:
            return await self.app(scope, receive, send)
        query = "&".join(sorted(p for p in scope["query_string"].decode("latin-1").split("&") if p))
        key = (path, query, b"gzip" in headers.get(b"accept-encoding", b""))
        hit = self.store.get(key)
        if hit is not None and hit[0] > time.monotonic():
            SimpleCache.hits += 1
            await send(hit[1])
            await send({"type": "http.response.body", "body": hit[2]})
            return
        SimpleCache.misses += 1
        start, chunks = {}, []

        async def capture(message):
            if message["type"] == "http.response.start":
                start.update(message)
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))
            await send(message)

        await self.app(scope, receive, capture)
        names = {k.lower(): v for k, v in start.get("headers", [])}
        if start.get("status") == 200 and b"set-cookie" not in names and b"no-store" not in names.get(b"cache-control", b""):
            if len(self.store) > 10_000:
                self.store.clear()
            self.store[key] = (time.monotonic() + ttl, start, b"".join(chunks))


@asynccontextmanager
async def lifespan(_app):
    await DB.start()
    events.SINK.start()
    yield
    events.SINK.stop()  # writes the events still buffered before the process exits
    await DB.stop()


app = FastAPI(title="Hanabi anime API (FastAPI)", version="0.1.0", lifespan=lifespan)
# ANIME_CACHE=1: a simple in-process response cache (same rules and TTLs as veloapi's), so that
# comparisons with veloapi's cache are fair. Off by default: plain FastAPI.
CACHE = os.environ.get("ANIME_CACHE", "0") == "1"
app.include_router(routes.make_router(fastapi, invalidate=SimpleCache.invalidate if CACHE else None))
app.add_middleware(GZipMiddleware, minimum_size=1000)


@app.get("/api/_cachestats", tags=["meta"])
def cache_stats() -> dict:
    """This process's response cache counters (for the load test)."""
    return {"pid": os.getpid(), "hits": SimpleCache.hits, "misses": SimpleCache.misses}


if CACHE:
    app.add_middleware(SimpleCache, rules=routes.CACHE_TTL)  # added last = outermost: caches gzip output
app.mount("/", StaticFiles(directory=Path(__file__).parent / "web", html=True), name="web")
