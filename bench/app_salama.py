"""Benchmark app on Salama. Same endpoints and same pydantic model as app_fastapi.py."""
import asyncio
import os
import sys

import asyncpg
from pydantic import BaseModel

from salama import Depends, Request, Salama

DSN = os.environ.get("BENCH_DSN", "postgresql://bench:bench@127.0.0.1:5432/bench")
POOL_SIZE = int(os.environ.get("BENCH_POOL_SIZE", "16"))


class Item(BaseModel):
    name: str
    price: float
    tags: list[str] = []
    quantity: int = 1


app = Salama()

# BENCH_MIDDLEWARE=cors -> native CORS (Rust); =python -> a Python @app.middleware
MIDDLEWARE = os.environ.get("BENCH_MIDDLEWARE", "none")
if MIDDLEWARE == "cors":
    app.add_cors(allow_origins=["https://example.com"])
elif MIDDLEWARE == "python":
    @app.middleware("http")
    async def add_header(request: Request, call_next):
        response = await call_next(request)
        response.headers["x-app"] = "salama"
        return response


@app.get("/plaintext")
def plaintext() -> str:
    return "Hello, World!"


@app.get("/json")
def json_endpoint() -> dict:
    return {"message": "Hello, World!"}


@app.get("/users/{user_id}")
def get_user(user_id: int, verbose: bool = False) -> dict:
    user = {"id": user_id, "name": f"user{user_id}"}
    if verbose:
        user["roles"] = ["reader", "writer"]
    return user


@app.post("/items")
def create_item(item: Item) -> dict:
    return {"name": item.name, "total": item.price * item.quantity, "tags": item.tags}


# --- database (one asyncpg pool per event loop) ----------------------------
_pools: dict = {}


@app.on_loop_startup
async def create_pool() -> None:
    try:
        _pools[asyncio.get_running_loop()] = await asyncpg.create_pool(DSN, min_size=POOL_SIZE, max_size=POOL_SIZE)
    except OSError as e:  # no Postgres: serve the non-DB routes anyway
        print(f"warning: no database at {DSN} ({e}); /db routes will fail", file=sys.stderr)


def get_pool():
    return _pools[asyncio.get_running_loop()]


@app.get("/db/{user_id}")
async def db_user(user_id: int, pool=Depends(get_pool)) -> dict:
    row = await pool.fetchrow("SELECT id, name, email, score FROM users WHERE id = $1", user_id)
    return dict(row)


@app.get("/db-top")
async def db_top(limit: int = 20, pool=Depends(get_pool)) -> list:
    rows = await pool.fetch("SELECT id, name, score FROM users ORDER BY score DESC, id LIMIT $1", limit)
    return [dict(r) for r in rows]


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8001
    app.run("127.0.0.1", port, threads=int(os.environ.get("SALAMA_THREADS", "0")),
            loops=int(os.environ.get("SALAMA_LOOPS", "0")), workers=int(os.environ.get("SALAMA_WORKERS", "1")))
