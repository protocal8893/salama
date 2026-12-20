"""High-volume event intake: views, clicks and watch time, buffered and written in batches.

POST /api/events puts events into a buffer in memory and answers 202 at once. A writer thread
takes them out every FLUSH_SECONDS (or as soon as BATCH events are waiting) and writes each
batch in one transaction:
  * the raw events (events table), with executemany: one round trip for the whole batch;
  * per-day counters (anime_daily), upserted from the batch's totals: "trending today" reads
    these, a few hundred rows, instead of counting millions of events.

Backpressure: when the database is slow or down, events wait in the buffer and the writer
retries with backoff. When the buffer holds MAX_BUFFER events, POST /api/events answers 503 with
Retry-After instead of growing without limit. At shutdown the writer writes what is left
(up to SHUTDOWN_SECONDS) before the process exits.

ANIME_EVENTS_FLUSH (s, default 1), ANIME_EVENTS_BATCH (default 5000), ANIME_EVENTS_MAX (default 200000).
"""
from __future__ import annotations

import asyncio
import collections
import datetime as dt
import os
import threading
import time

FLUSH_SECONDS = float(os.environ.get("ANIME_EVENTS_FLUSH", "1"))
BATCH = int(os.environ.get("ANIME_EVENTS_BATCH", "5000"))
MAX_BUFFER = int(os.environ.get("ANIME_EVENTS_MAX", "200000"))
SHUTDOWN_SECONDS = 15.0
KINDS = {"view": 1, "click": 2, "watch": 3}

INSERT_EVENT = ("INSERT INTO events (at, kind, anime_id, episode_id, user_id, seconds) "
                "VALUES ($1, $2, $3, $4, $5, $6)")
UPSERT_DAILY = ("INSERT INTO anime_daily (day, anime_id, views, clicks, watch_seconds) VALUES ($1, $2, $3, $4, $5) "
                "ON CONFLICT (day, anime_id) DO UPDATE SET views = anime_daily.views + excluded.views, "
                "clicks = anime_daily.clicks + excluded.clicks, "
                "watch_seconds = anime_daily.watch_seconds + excluded.watch_seconds")


def daily_rows(batch: list[tuple]) -> list[tuple]:
    """(day, anime_id, views, clicks, watch_seconds) totals of a batch of event rows."""
    totals: dict[tuple, list[int]] = {}
    for at, kind, anime_id, _ep, _user, seconds in batch:
        t = totals.setdefault((at.date(), anime_id), [0, 0, 0])
        if kind == 1:
            t[0] += 1
        elif kind == 2:
            t[1] += 1
        else:
            t[2] += seconds or 0
    # sorted: concurrent writers (several processes) lock the rows in the same order, no deadlock
    return [(day, a, *t) for (day, a), t in sorted(totals.items())]


class EventSink:
    """One per process. add() is called from any thread or event loop; one writer thread."""

    def __init__(self, db) -> None:
        self.db = db
        self.buf: collections.deque = collections.deque()
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.stopping = threading.Event()
        self.thread: threading.Thread | None = None
        self.stats = {"accepted": 0, "rejected": 0, "written": 0, "batches": 0, "failures": 0, "last_error": None}

    # ---- intake (request threads) ----
    def add(self, rows: list[tuple]) -> bool:
        """False when the buffer is full (the caller answers 503)."""
        with self.lock:
            if len(self.buf) + len(rows) > MAX_BUFFER or self.stopping.is_set():
                self.stats["rejected"] += len(rows)
                return False
            self.buf.extend(rows)
            self.stats["accepted"] += len(rows)
            full = len(self.buf) >= BATCH
        if full:
            self.wake.set()
        return True

    def pending(self) -> int:
        return len(self.buf)

    # ---- writer thread ----
    def start(self) -> None:
        with self.lock:
            if self.thread is None:
                self.thread = threading.Thread(target=lambda: asyncio.run(self._run()), name="anime-events", daemon=True)
                self.thread.start()

    def stop(self) -> None:
        """Write what is left, then end the writer (called at shutdown)."""
        self.stopping.set()
        self.wake.set()
        if self.thread is not None:
            self.thread.join(SHUTDOWN_SECONDS + 5)

    async def _run(self) -> None:
        await self.db.start()  # its own pool or connection, on this thread's event loop
        try:
            backoff = 0.0
            while not self.stopping.is_set():
                await asyncio.to_thread(self.wake.wait, backoff or FLUSH_SECONDS)
                self.wake.clear()
                backoff = await self._drain(backoff)
            # shutdown: no new events come in; write the rest, retrying until the deadline
            deadline = time.monotonic() + SHUTDOWN_SECONDS
            while self.buf and time.monotonic() < deadline:
                if await self._drain(0.0):
                    await asyncio.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
        finally:
            await self.db.stop()

    async def _drain(self, backoff: float) -> float:
        """Write everything buffered, batch by batch. Returns the wait before the next try:
        0 when all went well, growing (0.5 s ... 10 s) while the database fails."""
        while self.buf:
            with self.lock:
                batch = [self.buf.popleft() for _ in range(min(BATCH, len(self.buf)))]
            try:
                await self.db.write_events(INSERT_EVENT, batch, UPSERT_DAILY, daily_rows(batch))
            except Exception as e:  # noqa: BLE001 - database slow or down: keep the events, retry later
                with self.lock:
                    self.buf.extendleft(reversed(batch))
                self.stats["failures"] += 1
                self.stats["last_error"] = str(e)[:200]
                return min(max(backoff * 2, 0.5), 10.0)
            self.stats["written"] += len(batch)
            self.stats["batches"] += 1
        return 0.0


def _make_sink() -> EventSink:
    from db import DB

    return EventSink(DB)


SINK = _make_sink()


def parse(events: list[dict], user_id: int | None) -> list[tuple]:
    """Validated event rows (at, kind, anime_id, episode_id, user_id, seconds)."""
    now = dt.datetime.now(dt.timezone.utc)
    return [(now, KINDS[e["type"]], e["anime_id"], e.get("episode_id"), user_id,
             min(max(int(e.get("seconds") or 0), 0), 3600)) for e in events]
