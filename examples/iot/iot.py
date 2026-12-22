"""The IoT dashboard's logic, shared by the veloapi and FastAPI apps.

Devices send readings: {"d": "dev-17", "s": 3, "t": 1766361600123.4, "temp": 21.5, "hum": 40.2}
(d: device id, s: site 0..SITES-1, t: the device's clock in ms since 1970, temp in °C, hum in %),
one per message or a list of them, over a WebSocket (/ws/device) or HTTP POST (/api/ingest).

The server keeps, per site, rolling sums over the last WINDOW seconds (one bucket per second),
the last reading of every device, and raises an alert when a device's temperature goes above
TEMP_MAX. Viewers (/ws/dashboard) get:
  - "summary" several times a second: per-site counts and sums (not averages, so that partial
    summaries from several worker processes can be added up by the dashboard), readings/s,
    devices online, totals
  - "alert" at once, for each alert (it carries the device's "t", so a client can measure the
    time from the device's message to the viewer)

Environment: IOT_SITES (8), IOT_WINDOW (10 s), IOT_TEMP_MAX (60), IOT_TICK (0.25 s),
IOT_DB (a postgresql:// URL: store every reading, written in batches with executemany),
IOT_DRIVER (rust | asyncpg; default rust on veloapi, asyncpg on FastAPI).
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import threading
import time
from collections import deque

SITES = int(os.environ.get("IOT_SITES", "8"))
WINDOW = int(os.environ.get("IOT_WINDOW", "10"))
TEMP_MAX = float(os.environ.get("IOT_TEMP_MAX", "60"))
TICK = float(os.environ.get("IOT_TICK", "0.25"))
DB_URL = os.environ.get("IOT_DB", "")
SRC = f"{os.getpid()}"  # tells the dashboard which process a partial summary comes from


class BadReading(ValueError):
    pass


def parse(raw: str | bytes) -> list[tuple]:
    """One message -> [(device, site, t, temp, hum), ...]. Raises BadReading."""
    try:
        obj = json.loads(raw)
    except ValueError:
        raise BadReading("not JSON") from None
    items = obj if isinstance(obj, list) else [obj]
    if len(items) > 10_000:
        raise BadReading("at most 10000 readings per message")
    out = []
    for r in items:
        try:
            d = r["d"]
            s = int(r["s"])
            t = float(r["t"])
            temp = float(r["temp"])
            hum = float(r.get("hum", 0.0))
        except (KeyError, TypeError, ValueError):
            raise BadReading('each reading needs "d", "s", "t" and "temp"') from None
        if not isinstance(d, str) or not 0 < len(d) <= 64:
            raise BadReading('"d" must be a device id (1-64 characters)')
        if not 0 <= s < SITES:
            raise BadReading(f'"s" must be a site number 0..{SITES - 1}')
        if not (math.isfinite(t) and math.isfinite(temp) and math.isfinite(hum)):
            raise BadReading("numbers must be finite")
        out.append((d, s, t, temp, hum))
    return out


class Aggregator:
    """Rolling per-site statistics and alerts. Thread-safe (veloapi may call it from several
    event loops at once, in parallel on free-threaded Python)."""

    def __init__(self, sites: int = SITES, window: int = WINDOW, temp_max: float = TEMP_MAX):
        self.sites, self.window, self.temp_max = sites, window, temp_max
        self.lock = threading.Lock()
        # per site: one bucket per second of the window: [second, count, sum_temp, sum_hum, max_temp]
        self.buckets = [[[-1, 0, 0.0, 0.0, -math.inf] for _ in range(window)] for _ in range(sites)]
        self.last: dict[str, tuple] = {}  # device -> (site, t, temp, hum, seen_at)
        self.total = 0
        self.alerts_total = 0
        self.recent_alerts: deque = deque(maxlen=20)
        self.rejected = 0
        self.per_second: deque = deque(maxlen=window + 2)  # [second, count]

    def add(self, readings: list[tuple]) -> list[dict]:
        """Adds readings; returns the alerts they raise (to be published)."""
        now = time.time()
        sec = int(now)
        alerts = []
        with self.lock:
            ps = self.per_second
            if not ps or ps[-1][0] != sec:
                ps.append([sec, 0])
            ps[-1][1] += len(readings)
            self.total += len(readings)
            last = self.last
            for d, s, t, temp, hum in readings:
                b = self.buckets[s][sec % self.window]
                if b[0] != sec:
                    b[0], b[1], b[2], b[3], b[4] = sec, 0, 0.0, 0.0, -math.inf
                b[1] += 1
                b[2] += temp
                b[3] += hum
                if temp > b[4]:
                    b[4] = temp
                prev = last.get(d)
                last[d] = (s, t, temp, hum, now)
                # an alert when the temperature goes above the limit (not again while it stays there)
                if temp > self.temp_max and (prev is None or prev[2] <= self.temp_max):
                    a = {"type": "alert", "d": d, "s": s, "temp": temp, "t": t, "at": now * 1000.0}
                    alerts.append(a)
                    self.recent_alerts.append(a)
            self.alerts_total += len(alerts)
        return alerts

    def summary(self) -> dict:
        now = time.time()
        sec = int(now)
        oldest = sec - self.window + 1
        with self.lock:
            sites = []
            for site in self.buckets:
                c = st = sh = 0.0
                mx = -math.inf
                for b in site:
                    if b[0] >= oldest:
                        c += b[1]
                        st += b[2]
                        sh += b[3]
                        mx = max(mx, b[4])
                sites.append([int(c), round(st, 3), round(sh, 3), mx if mx > -math.inf else None])
            # readings/s: the last complete second
            rate = next((n for s, n in reversed(self.per_second) if s == sec - 1), 0)
            online_since = now - self.window
            online = sum(1 for v in self.last.values() if v[4] >= online_since)
            return {"type": "summary", "src": SRC, "at": now * 1000.0, "window": self.window,
                    "sites": sites, "rate": rate, "online": online, "devices": len(self.last),
                    "total": self.total, "alerts": self.alerts_total, "rejected": self.rejected}

    def device(self, d: str) -> dict | None:
        with self.lock:
            v = self.last.get(d)
        if v is None:
            return None
        return {"d": d, "s": v[0], "t": v[1], "temp": v[2], "hum": v[3], "seen": v[4] * 1000.0}

    def recent(self) -> list[dict]:
        with self.lock:
            return list(self.recent_alerts)


# ------------------------------------------------------------------ optional storage

SCHEMA = """
CREATE TABLE IF NOT EXISTS iot_readings (
    device text NOT NULL,
    site   int  NOT NULL,
    t      double precision NOT NULL,   -- the device's clock, ms since 1970
    temp   real NOT NULL,
    hum    real NOT NULL
);
"""
INSERT = "INSERT INTO iot_readings (device, site, t, temp, hum) VALUES ($1, $2, $3, $4, $5)"


class Store:
    """Buffers readings and writes them in batches (one executemany per flush, every second or
    every 5,000 readings). The buffer is bounded: if the database falls behind, the oldest
    unwritten readings are dropped and counted (the live dashboard does not wait for it)."""

    def __init__(self, driver: str, url: str = DB_URL, max_buffer: int = 200_000):
        self.driver, self.url = driver, url
        self.buf: list[tuple] = []
        self.lock = threading.Lock()
        self.max_buffer = max_buffer
        self.written = self.dropped = self.batches = 0
        self.db = None
        self.wake: asyncio.Event | None = None

    async def open(self) -> None:
        if self.driver == "rust":
            import veloapi

            self.db = veloapi.Postgres(self.url, max_size=4)
            await self.db.execute(SCHEMA)
        else:
            import asyncpg

            self.db = await asyncpg.create_pool(self.url, min_size=1, max_size=4)
            async with self.db.acquire() as c:
                await c.execute(SCHEMA)

    def add(self, readings: list[tuple]) -> None:
        with self.lock:
            self.buf.extend(readings)
            over = len(self.buf) - self.max_buffer
            if over > 0:
                del self.buf[:over]
                self.dropped += over

    async def flush(self) -> int:
        with self.lock:
            rows, self.buf = self.buf, []
        if not rows:
            return 0
        rows = [(d, s, t, temp, hum) for d, s, t, temp, hum in rows]
        try:
            for i in range(0, len(rows), 5000):
                part = rows[i:i + 5000]
                if self.driver == "rust":
                    await self.db.executemany(INSERT, part)
                else:
                    async with self.db.acquire() as c:
                        await c.executemany(INSERT, part)
                self.batches += 1
                self.written += len(part)
        except Exception as e:  # keep the live side running; count what was lost
            print(f"iot: storing readings failed: {e}", flush=True)
            self.dropped += len(rows)
        return len(rows)

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), 1.0)
            except asyncio.TimeoutError:
                pass
            await self.flush()

    async def close(self) -> None:
        await self.flush()
        if self.db is not None and self.driver != "rust":
            await self.db.close()

    def stats(self) -> dict:
        return {"driver": self.driver, "written": self.written, "batches": self.batches,
                "dropped": self.dropped, "buffered": len(self.buf)}
