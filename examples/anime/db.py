"""Database access shared by app_velo.py and app_fastapi.py.

ANIME_DB=postgresql://user:pass@host/db  -> Postgres through asyncpg (one pool per event loop)
ANIME_DB=path/to/file.db (default anime.db next to this file) -> SQLite (one connection per thread)
ANIME_DRIVER=rust (with a Postgres ANIME_DB) -> veloapi.Postgres: one pool in Rust for the whole
process (tokio-postgres), and fetch_json() for rows that go out unchanged

All SQL is written for Postgres with $1, $2 ... placeholders; for SQLite they become ?1, ?2 ...
Rows come back as dicts.
"""
from __future__ import annotations

import asyncio
import datetime
import functools
import os
import re
import sqlite3
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
URL = os.environ.get("ANIME_DB", str(HERE / "anime.db"))
IS_PG = URL.startswith(("postgres://", "postgresql://"))
POOL_SIZE = int(os.environ.get("ANIME_POOL_SIZE", "10"))
DRIVER = os.environ.get("ANIME_DRIVER", "asyncpg")

sqlite3.register_adapter(datetime.datetime, lambda d: d.isoformat())
sqlite3.register_adapter(datetime.date, lambda d: d.isoformat())


class PgDB:
    kind = "postgres"

    def __init__(self) -> None:
        self.pools: dict = {}

    async def start(self) -> None:
        import asyncpg

        loop = asyncio.get_running_loop()
        if loop not in self.pools:
            self.pools[loop] = await asyncpg.create_pool(URL, min_size=2, max_size=POOL_SIZE)
        await ensure_schema(self)

    async def stop(self) -> None:
        pool = self.pools.pop(asyncio.get_running_loop(), None)
        if pool is not None:
            await pool.close()

    def _pool(self):
        return self.pools[asyncio.get_running_loop()]

    async def fetch(self, sql: str, *args) -> list[dict]:
        return [dict(r) for r in await self._pool().fetch(sql, *_pg_args(args))]

    async def fetchrow(self, sql: str, *args) -> dict | None:
        r = await self._pool().fetchrow(sql, *_pg_args(args))
        return dict(r) if r is not None else None

    async def fetchval(self, sql: str, *args):
        return await self._pool().fetchval(sql, *_pg_args(args))

    async def execute(self, sql: str, *args) -> None:
        await self._pool().execute(sql, *_pg_args(args))

    async def write_events(self, insert: str, rows: list, upsert: str, daily: list) -> None:
        """Both statements in one transaction (events.py)."""
        async with self._pool().acquire() as c, c.transaction():
            await c.executemany(insert, rows)
            await c.executemany(upsert, daily)


def _pg_args(args: tuple) -> tuple:
    """Postgres text cannot hold NUL characters (the query fails); drop them from text parameters."""
    if any(isinstance(a, str) and "\x00" in a for a in args):
        return tuple(a.replace("\x00", "") if isinstance(a, str) else a for a in args)
    return args


class RustPgDB:
    """Postgres through veloapi.Postgres: one Rust pool shared by every event loop and thread."""

    kind = "postgres-rust"

    def __init__(self) -> None:
        self.db = None
        self.users = 0
        self.lock = threading.Lock()

    async def start(self) -> None:
        from veloapi import Postgres

        with self.lock:
            if self.db is None:
                # the asyncpg setup uses POOL_SIZE per event loop; one shared pool gets the same total
                self.db = Postgres(URL, max_size=int(os.environ.get("ANIME_RUST_POOL", str(POOL_SIZE * 2))))
            self.users += 1
        await ensure_schema(self)

    async def stop(self) -> None:
        with self.lock:
            self.users -= 1
            if self.users == 0 and self.db is not None:
                self.db.close()
                self.db = None

    async def fetch(self, sql: str, *args) -> list[dict]:
        return await self.db.fetch(sql, *_pg_args(args))

    async def fetchrow(self, sql: str, *args) -> dict | None:
        return await self.db.fetchrow(sql, *_pg_args(args))

    async def fetchval(self, sql: str, *args):
        return await self.db.fetchval(sql, *_pg_args(args))

    async def execute(self, sql: str, *args) -> None:
        await self.db.execute(sql, *_pg_args(args))

    def loader(self, sql: str, **kw):
        """See veloapi.Loader. Usable before start(): it only calls fetch(), when there are keys."""
        from veloapi import Loader

        return Loader(self, sql, (), kw.get("key", "id"), kw.get("many", False), 1000)

    async def fetch_json(self, sql: str, *args):
        return await self.db.fetch_json(sql, *_pg_args(args))

    async def fetchrow_json(self, sql: str, *args):
        return await self.db.fetchrow_json(sql, *_pg_args(args))

    async def write_events(self, insert: str, rows: list, upsert: str, daily: list) -> None:
        """Both statements in one transaction (events.py); each executemany is one round trip."""
        async with self.db.transaction() as tx:
            await tx.executemany(insert, rows)
            await tx.executemany(upsert, daily)


_PARAM = re.compile(r"\$(\d+)")


@functools.lru_cache(maxsize=512)
def _to_sqlite(sql: str) -> str:
    return _PARAM.sub(r"?\1", sql)


def _dict_row(cur: sqlite3.Cursor, row: tuple) -> dict:
    return {d[0]: v for d, v in zip(cur.description, row)}


class SqliteDB:
    """Queries run directly on the calling thread (they take well under a millisecond)."""

    kind = "sqlite"

    def __init__(self) -> None:
        self.local = threading.local()

    async def start(self) -> None:
        if not Path(URL).exists():
            raise SystemExit(f"database {URL} not found: run  python load_db.py  first")
        await ensure_schema(self)

    async def stop(self) -> None:
        pass

    def _conn(self) -> sqlite3.Connection:
        c = getattr(self.local, "conn", None)
        if c is None:
            c = sqlite3.connect(URL, timeout=10, isolation_level=None, check_same_thread=False)
            c.row_factory = _dict_row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            c.execute("PRAGMA foreign_keys=ON")
            self.local.conn = c
        return c

    # Reads take well under a millisecond and run on the event loop. Writes can wait for SQLite's
    # write lock (up to the 10 s timeout) and run in a thread, so the loop keeps serving meanwhile.
    async def fetch(self, sql: str, *args) -> list[dict]:
        if _is_write(sql):
            return await asyncio.to_thread(lambda: self._conn().execute(_to_sqlite(sql), args).fetchall())
        return self._conn().execute(_to_sqlite(sql), args).fetchall()

    async def fetchrow(self, sql: str, *args) -> dict | None:
        if _is_write(sql):
            return await asyncio.to_thread(lambda: self._conn().execute(_to_sqlite(sql), args).fetchone())
        return self._conn().execute(_to_sqlite(sql), args).fetchone()

    async def fetchval(self, sql: str, *args):
        row = self._conn().execute(_to_sqlite(sql), args).fetchone()
        return None if row is None else next(iter(row.values()))

    async def execute(self, sql: str, *args) -> None:
        await asyncio.to_thread(lambda: self._conn().execute(_to_sqlite(sql), args))

    async def write_events(self, insert: str, rows: list, upsert: str, daily: list) -> None:
        def write():
            c = self._conn()
            c.execute("BEGIN IMMEDIATE")
            try:
                c.executemany(_to_sqlite(insert), rows)
                c.executemany(_to_sqlite(upsert), daily)
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise
        await asyncio.to_thread(write)


def _is_write(sql: str) -> bool:
    return sql.lstrip()[:6].upper() in ("INSERT", "UPDATE", "DELETE")


_schema_lock = threading.Lock()
_schema_done = [False]


async def ensure_schema(db) -> None:
    """Apply schema changes made after load_db.py built the database (once per process)."""
    import queries

    with _schema_lock:  # several event loops start at once
        if _schema_done[0]:
            return
        for sql in queries.ENSURE_SCHEMA + (queries.EVENTS_SCHEMA_SQLITE if db.kind == "sqlite" else queries.EVENTS_SCHEMA_PG):
            try:
                await db.execute(sql)
            except Exception as e:  # noqa: BLE001
                raise SystemExit(f"database schema update failed ({e}).\n"
                                 f"Duplicate reviews (one user, one anime)? Run  python migrate.py  once.") from None
        _schema_done[0] = True


if IS_PG:
    DB = RustPgDB() if DRIVER == "rust" else PgDB()
else:
    DB = SqliteDB()
