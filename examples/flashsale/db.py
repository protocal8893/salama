"""Database access for the flash-sale shop: the same small interface on two drivers.

FS_DRIVER=rust (default with veloapi) -> veloapi.Postgres, one pool in Rust for the process
FS_DRIVER=asyncpg                     -> asyncpg, one pool per event loop (what FastAPI apps use)

Both offer fetchrow / fetchval / execute and run_in_transaction(fn, *args, isolation=...), which
calls `await fn(tx, *args)` inside a transaction and runs it again when Postgres aborts it because
of a concurrent transaction (serialization failure or deadlock).
"""
from __future__ import annotations

import asyncio
import os
import random
import threading

URL = os.environ.get("FS_DB", "postgresql://bench:bench@127.0.0.1:5432/bench")
POOL_SIZE = int(os.environ.get("FS_POOL", "20"))
PSP_POOL_SIZE = int(os.environ.get("FS_PSP_POOL", "10"))  # the mock payment provider's own connections
RETRYABLE = {"40001", "40P01"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS fs_products (
    id            int PRIMARY KEY,
    name          text NOT NULL,
    price_cents   int NOT NULL CHECK (price_cents > 0),
    initial_stock int NOT NULL,
    stock         int NOT NULL CHECK (stock >= 0),          -- the database refuses to oversell
    starts_at     timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS fs_orders (
    id           bigserial PRIMARY KEY,
    product_id   int NOT NULL REFERENCES fs_products(id),
    user_id      text NOT NULL,
    idem_key     text NOT NULL,
    status       text NOT NULL CHECK (status IN ('pending', 'paid', 'failed')),
    amount_cents int NOT NULL,
    reason       text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (user_id, idem_key)                              -- the same request twice = one order
);
-- one item per user and product (an order whose payment failed does not count)
CREATE UNIQUE INDEX IF NOT EXISTS fs_orders_one_per_user
    ON fs_orders (product_id, user_id) WHERE status <> 'failed';
-- the payment provider's own records (stands in for an outside service): one row per order
CREATE TABLE IF NOT EXISTS fs_psp (
    order_id     bigint PRIMARY KEY,
    amount_cents int NOT NULL,
    status       text NOT NULL CHECK (status IN ('charged', 'refunded', 'voided')),
    charged_at   timestamptz,
    updated_at   timestamptz NOT NULL DEFAULT now()
);
"""


def sqlstate(e: BaseException) -> str | None:
    return getattr(e, "sqlstate", None)


class RustDB:
    kind = "rust"

    def __init__(self) -> None:
        self.db = None
        self.users = 0
        self.lock = threading.Lock()

    async def start(self) -> None:
        from veloapi import Postgres

        with self.lock:
            if self.db is None:
                self.db = Postgres(URL, max_size=self.pool_size)
            self.users += 1

    async def stop(self) -> None:
        with self.lock:
            self.users -= 1
            if self.users == 0 and self.db is not None:
                self.db.close()
                self.db = None

    async def fetchrow(self, sql, *args):
        return await self.db.fetchrow(sql, *args)

    async def fetchval(self, sql, *args):
        return await self.db.fetchval(sql, *args)

    async def fetch(self, sql, *args):
        return await self.db.fetch(sql, *args)

    async def execute(self, sql, *args):
        return await self.db.execute(sql, *args)

    async def run_in_transaction(self, fn, *args, isolation=None, retries=10):
        return await self.db.run_in_transaction(fn, *args, isolation=isolation, retries=retries)


class _AsyncpgTx:
    """asyncpg connection with the same methods (rows as dicts)."""

    def __init__(self, conn) -> None:
        self.c = conn

    async def fetchrow(self, sql, *args):
        r = await self.c.fetchrow(sql, *args)
        return dict(r) if r is not None else None

    async def fetchval(self, sql, *args):
        return await self.c.fetchval(sql, *args)

    async def fetch(self, sql, *args):
        return [dict(r) for r in await self.c.fetch(sql, *args)]

    async def execute(self, sql, *args):
        status = await self.c.execute(sql, *args)  # "UPDATE 1"
        tail = status.rsplit(" ", 1)[-1]
        return int(tail) if tail.isdigit() else 0


class AsyncpgDB:
    kind = "asyncpg"

    def __init__(self) -> None:
        self.pools: dict = {}

    async def start(self) -> None:
        import asyncpg

        loop = asyncio.get_running_loop()
        if loop not in self.pools:
            self.pools[loop] = await asyncpg.create_pool(URL, min_size=2, max_size=self.pool_size)

    async def stop(self) -> None:
        pool = self.pools.pop(asyncio.get_running_loop(), None)
        if pool is not None:
            await pool.close()

    def _pool(self):
        return self.pools[asyncio.get_running_loop()]

    async def fetchrow(self, sql, *args):
        r = await self._pool().fetchrow(sql, *args)
        return dict(r) if r is not None else None

    async def fetchval(self, sql, *args):
        return await self._pool().fetchval(sql, *args)

    async def fetch(self, sql, *args):
        return [dict(r) for r in await self._pool().fetch(sql, *args)]

    async def execute(self, sql, *args):
        async with self._pool().acquire() as c:
            return await _AsyncpgTx(c).execute(sql, *args)

    async def run_in_transaction(self, fn, *args, isolation=None, retries=10):
        iso = {None: "read_committed", "read committed": "read_committed",
               "repeatable read": "repeatable_read", "serializable": "serializable"}[isolation]
        for attempt in range(retries + 1):
            try:
                async with self._pool().acquire() as c, c.transaction(isolation=iso):
                    return await fn(_AsyncpgTx(c), *args)
            except Exception as e:
                if sqlstate(e) not in RETRYABLE or attempt == retries:
                    raise
            await asyncio.sleep(random.uniform(0, 0.002 * 2 ** min(attempt, 6)))


def make_db(default: str, pool_size: int | None = None):
    driver = os.environ.get("FS_DRIVER", default)
    db = RustDB() if driver == "rust" else AsyncpgDB()
    db.pool_size = pool_size or POOL_SIZE
    return db
