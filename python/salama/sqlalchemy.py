"""Async SQLAlchemy on several event loops.

A connection of an async driver works only on the event loop that opened it. salama runs one loop per CPU core on
free-threaded Python (3.14t), so one engine for the whole app needs a pool that keeps the loops apart:

    from salama.sqlalchemy import PerLoopPool

    engine = create_async_engine(URL, poolclass=PerLoopPool, pool_size=2, max_overflow=2)

`pool_size` and `max_overflow` count per event loop: 8 loops with 2 + 2 open up to 32 connections. Without it salama
runs such an app on one event loop, which is what happens on ordinary Python anyway.
"""
from __future__ import annotations

import asyncio
import gc
import sys
import threading
import weakref
from typing import Any

__all__ = ["PerLoopPool"]


def _shared_engines() -> list:
    """The AsyncEngines alive now whose pool would hand a connection of one event loop to another."""
    sa = sys.modules.get("sqlalchemy.ext.asyncio")
    if sa is None:
        return []
    from sqlalchemy.pool import NullPool
    fine = (NullPool, *([globals()["PerLoopPool"]] if "PerLoopPool" in globals() else []))
    return [e for e in gc.get_objects() if type(e) is sa.AsyncEngine and not isinstance(e.sync_engine.pool, fine)]


def _make(base: type) -> type:
    class PerLoopPool(base):
        """A pool of connections for each event loop. See `salama.sqlalchemy`."""

        def __init__(self, *args: Any, **kwargs: Any):
            super().__init__(*args, **kwargs)
            self._of_one_loop = False
            self._pools: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
            self._lock = threading.Lock()
            self._emptied = threading.local()

        def _mine(self) -> Any:
            loop = asyncio.get_running_loop()
            with self._lock:
                pool = self._pools.get(loop)
                if pool is None:
                    pool = self._pools[loop] = super().recreate()
                    pool._of_one_loop = True
            return pool

        def _do_get(self) -> Any:
            # the connection belongs to the inner pool from here on, and goes back to it
            return super()._do_get() if self._of_one_loop else self._mine()._do_get()

        def dispose(self) -> None:
            """Closes the connections of the running loop: each loop closes its own (`await engine.dispose()` in
            the lifespan, which salama enters on every loop)."""
            if self._of_one_loop:
                return super().dispose()
            with self._lock:
                pool = self._pools.pop(asyncio.get_running_loop(), None)
            if pool is not None:
                pool.dispose()
            self._emptied.now = True

        def recreate(self) -> Any:
            if getattr(self._emptied, "now", False):  # the second half of engine.dispose(): keep the other loops' pools
                self._emptied.now = False
                return self
            return super().recreate()

        def _all(self) -> list:
            with self._lock:
                return [self] if self._of_one_loop else list(self._pools.values())

        def checkedin(self) -> int:
            return sum(base.checkedin(p) for p in self._all())

        def checkedout(self) -> int:
            return sum(base.checkedout(p) for p in self._all())

        def status(self) -> str:
            return base.status(self) if self._of_one_loop else (
                f"{len(self._all())} event loops, connections in pool: {self.checkedin()}, checked out: {self.checkedout()}")

    PerLoopPool.__module__, PerLoopPool.__qualname__ = __name__, "PerLoopPool"
    return PerLoopPool


def __getattr__(name: str) -> Any:  # SQLAlchemy is imported only by those who use it
    if name != "PerLoopPool":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    try:
        from sqlalchemy.pool import AsyncAdaptedQueuePool
    except ImportError as e:
        raise ImportError("salama.sqlalchemy needs SQLAlchemy: pip install sqlalchemy") from e
    return globals().setdefault("PerLoopPool", _make(AsyncAdaptedQueuePool))
