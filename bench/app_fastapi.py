"""Benchmark app on FastAPI. Same endpoints and model as app_salama.py.

Handlers are `async def`, FastAPI's fastest path (sync `def` goes through a threadpool).
"""
import asyncio
import os
import sys
from contextlib import asynccontextmanager

import asyncpg
from fastapi import Depends, FastAPI
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel

DSN = os.environ.get("BENCH_DSN", "postgresql://bench:bench@127.0.0.1:5432/bench")
POOL_SIZE = int(os.environ.get("BENCH_POOL_SIZE", "16"))
_pools: dict = {}  # one per event loop: Granian runs several in one process on free-threaded Python


@asynccontextmanager
async def lifespan(app):
    here = asyncio.get_running_loop()
    try:
        _pools[here] = await asyncpg.create_pool(DSN, min_size=POOL_SIZE, max_size=POOL_SIZE)
    except OSError as e:  # no Postgres: serve the non-DB routes anyway
        print(f"warning: no database at {DSN} ({e}); /db routes will fail", file=sys.stderr)
    yield
    if here in _pools:
        await _pools.pop(here).close()


async def get_pool():
    return _pools[asyncio.get_running_loop()]


class Item(BaseModel):
    name: str
    price: float
    tags: list[str] = []
    quantity: int = 1


app = FastAPI(lifespan=lifespan)

MIDDLEWARE = os.environ.get("BENCH_MIDDLEWARE", "none")
if MIDDLEWARE == "cors":
    from fastapi.middleware.cors import CORSMiddleware

    app.add_middleware(CORSMiddleware, allow_origins=["https://example.com"])
elif MIDDLEWARE == "python":
    @app.middleware("http")
    async def add_header(request, call_next):
        response = await call_next(request)
        response.headers["x-app"] = "fastapi"
        return response


@app.get("/plaintext", response_class=PlainTextResponse)
async def plaintext() -> str:
    return "Hello, World!"


@app.get("/json")
async def json_endpoint() -> dict:
    return {"message": "Hello, World!"}


@app.get("/users/{user_id}")
async def get_user(user_id: int, verbose: bool = False) -> dict:
    user = {"id": user_id, "name": f"user{user_id}"}
    if verbose:
        user["roles"] = ["reader", "writer"]
    return user


@app.post("/items")
async def create_item(item: Item) -> dict:
    return {"name": item.name, "total": item.price * item.quantity, "tags": item.tags}


@app.get("/db/{user_id}")
async def db_user(user_id: int, pool=Depends(get_pool)) -> dict:
    row = await pool.fetchrow("SELECT id, name, email, score FROM users WHERE id = $1", user_id)
    return dict(row)


@app.get("/db-top")
async def db_top(limit: int = 20, pool=Depends(get_pool)) -> list:
    rows = await pool.fetch("SELECT id, name, score FROM users ORDER BY score DESC, id LIMIT $1", limit)
    return [dict(r) for r in rows]
