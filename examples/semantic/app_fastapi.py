"""The same semantic search on FastAPI, for comparison (same routes.py).

    uvicorn app_fastapi:app --port 8011 [--workers 4]
    SEM_CACHE=1   a small in-process response cache (FastAPI has none built in), 300 s
"""
import contextlib
import os
import time

import fastapi
from fastapi import FastAPI

import catalog
import routes


class SimpleCache:
    """Pure ASGI cache for GET 200 responses, keyed by path + query string. One dict per process."""

    def __init__(self, app, ttl: float = 300):
        self.app, self.ttl, self.store = app, ttl, {}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "GET" or not scope["path"].startswith("/api/s"):
            return await self.app(scope, receive, send)
        key = (scope["path"], scope["query_string"])
        hit = self.store.get(key)
        if hit and hit[0] > time.monotonic():
            await send({"type": "http.response.start", "status": 200, "headers": hit[1]})
            return await send({"type": "http.response.body", "body": hit[2]})
        start, body = {}, []

        async def keep(msg):
            if msg["type"] == "http.response.start":
                start.update(msg)
            elif msg["type"] == "http.response.body":
                body.append(msg.get("body", b""))
                if not msg.get("more_body") and start.get("status") == 200:
                    self.store[key] = (time.monotonic() + self.ttl, start["headers"], b"".join(body))
            await send(msg)

        await self.app(scope, receive, keep)


@contextlib.asynccontextmanager
async def lifespan(_app):
    catalog.index()
    yield


app = FastAPI(title="Semantic anime search (FastAPI)", lifespan=lifespan)
app.include_router(routes.make_router(fastapi, cache=os.environ.get("SEM_CACHE") == "1"))
if os.environ.get("SEM_CACHE") == "1":
    app.add_middleware(SimpleCache)
