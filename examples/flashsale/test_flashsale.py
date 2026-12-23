"""Correctness tests for the flash-sale shop, run against real servers and Postgres.

    python test_flashsale.py            # salama (Rust driver) and FastAPI (asyncpg), every strategy
    python test_flashsale.py --quick    # salama + the recommended strategy only

Each scenario starts the server, opens a sale and sends hundreds of buys at once (more buyers than
items, the same request twice, the same user with several keys, payments that fail or time out),
then checks the answers against the database and the database against the invariants.
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import subprocess
import sys
import time
import urllib.request
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
PY = sys.executable
ADMIN = {"X-Admin-Token": "dev-admin"}
results: list[tuple[str, bool]] = []


def check(name: str, got, want) -> None:
    ok = got == want
    results.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"\n     got  {got!r}\n     want {want!r}"), flush=True)


# ------------------------------------------------------------------ servers

def start(fw: str, port: int, env_extra: dict) -> subprocess.Popen:
    env = {**os.environ, **env_extra}
    if fw == "salama":
        cmd = [PY, "app_salama.py", str(port)]
    else:
        cmd = [PY, "-m", "uvicorn", "app_fastapi:app", "--port", str(port), "--log-level", "warning"]
        if env.get("WORKERS", "1") != "1":
            cmd += ["--workers", env["WORKERS"]]
    # the server's output goes to a file: a pipe nobody reads fills up and blocks the server
    log = open(HERE / f".server-{port}.log", "wb")
    p = subprocess.Popen(cmd, cwd=HERE, env=env, stdout=log, stderr=subprocess.STDOUT)
    p.log_path = log.name
    workers = int(env.get("WORKERS", "1"))
    seen: set = set()
    deadline = time.time() + 90
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2) as r:
                seen.add(json.load(r)["pid"])
            if len(seen) >= workers:
                return p
        except OSError:
            if p.poll() is not None:
                raise RuntimeError(Path(p.log_path).read_text(errors="replace")[-2000:])
            time.sleep(0.2)
    stop(p)
    raise RuntimeError("server did not start")


def stop(p: subprocess.Popen) -> None:
    if p.poll() is None:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
        else:
            p.terminate()
        p.wait(10)


# ------------------------------------------------------------------ a tiny HTTP client (many at once)

async def call(port: int, method: str, path: str, headers: dict | None = None, body: dict | None = None):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    data = json.dumps(body).encode() if body is not None else b""
    head = [f"{method} {path} HTTP/1.1", f"Host: 127.0.0.1:{port}", "Connection: close", f"Content-Length: {len(data)}"]
    if body is not None:
        head.append("Content-Type: application/json")
    head += [f"{k}: {v}" for k, v in (headers or {}).items()]
    writer.write(("\r\n".join(head) + "\r\n\r\n").encode() + data)
    await writer.drain()
    raw = await reader.read()
    writer.close()
    head, _, rest = raw.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split()[1])
    hdrs = {k.lower(): v.strip() for k, v in (l.split(":", 1) for l in lines[1:] if ":" in l)}
    if hdrs.get("transfer-encoding") == "chunked":
        out, buf = b"", rest
        while True:
            size_line, _, buf = buf.partition(b"\r\n")
            n = int(size_line, 16)
            if n == 0:
                break
            out, buf = out + buf[:n], buf[n + 2:]
        rest = out
    return status, hdrs, (json.loads(rest) if rest else None)


def buy(port, pid, user, key):
    return call(port, "POST", f"/api/products/{pid}/buy", {"X-User-Id": user, "Idempotency-Key": key})


# ------------------------------------------------------------------ scenarios

async def rush(port: int, label: str, stock: int, users: int, pid: int = 1) -> None:
    """More buyers than stock, all at once: some send the same request twice, some try twice
    with new keys, payments fail (20%) or time out (5%)."""
    await call(port, "POST", "/api/admin/reset", ADMIN, {"product_id": pid, "stock": stock, "starts_in": 0})
    jobs = []
    for i in range(users):
        u = f"u{i}"
        jobs.append((u, f"{u}-a"))
        if i % 5 == 0:
            jobs.append((u, f"{u}-a"))  # double click: same key
        if i % 7 == 0:
            jobs.append((u, f"{u}-b"))  # a second order attempt
    random.shuffle(jobs)
    sem = asyncio.Semaphore(200)  # sockets at once (Windows backlog)

    async def one(u, k):
        async with sem:
            return u, k, *(await buy(port, pid, u, k))

    answers = await asyncio.gather(*(one(u, k) for u, k in jobs))
    codes = Counter(a[2] for a in answers)
    # 503 "busy" (SERIALIZABLE gave up after its retries) is an honest answer; anything else is a bug
    errors = {c: n for c, n in codes.items() if c >= 500 and c != 503}
    check(f"{label}: no server errors", errors, {})
    busy = [b for u, k, s, h, b in answers if s == 503]
    check(f"{label}: 503 only as 'busy, try again'", all(b and b.get("error") == "busy" for b in busy), True)

    # repeats of a request got the first answer (or 'still paying' while it was in flight)
    by_req: dict = {}
    for u, k, status, h, body in answers:
        by_req.setdefault((u, k), []).append((status, body))
    mismatch = 0
    for (u, k), got in by_req.items():
        oids = {b.get("order_id") for s, b in got if b and "order_id" in b}
        if len(oids) > 1:
            mismatch += 1
    check(f"{label}: a repeated request never makes a second order", mismatch, 0)

    c = (await call(port, "GET", f"/api/admin/check/{pid}", ADMIN))[2]
    check(f"{label}: invariants hold in the database", (c["ok"], c["rules"]), (True, {k: True for k in c["rules"]}))
    paid_answers = len({(u, k) for u, k, s, h, b in answers if s in (200, 201) and b.get("status") == "paid"})
    check(f"{label}: every 'paid' answer is a paid order", paid_answers, c["paid"])
    paid_orders: dict = {}
    for u, k, s, h, b in answers:
        if s in (200, 201) and b.get("status") == "paid":
            paid_orders.setdefault(u, set()).add(b["order_id"])
    check(f"{label}: nobody was told they got two", max(map(len, paid_orders.values()), default=0) <= 1, True)
    # nothing is left half-done; items whose payment failed late may be back on sale
    check(f"{label}: nothing left pending, every item sold or back in stock",
          (c["pending"], c["paid"] + c["stock"]), (0, stock))
    print(f"     answers {dict(sorted(codes.items()))}, failed payments {c['failed']}", flush=True)


async def basics(port: int, label: str) -> None:
    await call(port, "POST", "/api/admin/reset", ADMIN, {"product_id": 2, "stock": 2, "starts_in": 3600})
    s, h, b = await buy(port, 2, "early", "k")
    check(f"{label}: before the start time", (s, b.get("error")), (409, "not_started"))
    await call(port, "POST", "/api/admin/reset", ADMIN, {"product_id": 2, "stock": 1, "starts_in": 0})
    first = await buy(port, 2, "x", "k1")
    again = await buy(port, 2, "x", "k1")
    check(f"{label}: replay answers like the first time", (again[0], again[1].get("idempotent-replayed"), again[2]["order_id"]),
          (200 if first[0] == 201 else first[0], "true", first[2]["order_id"]))
    if first[0] == 201:
        s, h, b = await buy(port, 2, "x", "k2")
        check(f"{label}: one per user", (s, b.get("error")), (409, "already_bought"))
        s, h, b = await buy(port, 2, "y", "k1")
        check(f"{label}: sold out", (s, b.get("error")), (409, "sold_out"))
        s, h, b = await buy(port, 3, "x", "k1")
        check(f"{label}: a key belongs to one purchase", (s, b.get("error")), (422, "idempotency_key_reused"))
    s, h, b = await call(port, "GET", f"/api/orders/{first[2]['order_id']}", {"X-User-Id": "someone-else"})
    check(f"{label}: an order is only shown to its buyer", s, 404)
    s, h, b = await call(port, "POST", "/api/products/2/buy", {"X-User-Id": "x"})
    check(f"{label}: Idempotency-Key is required", s, 422)
    s, h, b = await call(port, "POST", "/api/admin/reset", {}, {"stock": 1})
    check(f"{label}: admin needs the token", s, 403)


async def crash_recovery(port: int, label: str, pg) -> None:
    """An order left 'pending' by a crash: reconcile() pays it if the provider has the charge,
    otherwise voids it and puts the item back on sale."""
    await call(port, "POST", "/api/admin/reset", ADMIN, {"product_id": 4, "stock": 5, "starts_in": 0})
    # what a crash after reserve looks like: stock taken, order pending, one of them charged
    await pg.execute("UPDATE fs_products SET stock = stock - 2 WHERE id = 4")
    a = await pg.fetchval("INSERT INTO fs_orders (product_id, user_id, idem_key, status, amount_cents) VALUES (4, 'c1', 'k', 'pending', 99000) RETURNING id")
    b = await pg.fetchval("INSERT INTO fs_orders (product_id, user_id, idem_key, status, amount_cents) VALUES (4, 'c2', 'k', 'pending', 99000) RETURNING id")
    await pg.execute("INSERT INTO fs_psp (order_id, amount_cents, status, charged_at) VALUES ($1, 99000, 'charged', now())", a)
    s, h, r = await call(port, "POST", "/api/admin/reconcile?older_than=0", ADMIN)
    c = (await call(port, "GET", "/api/admin/check/4", ADMIN))[2]
    check(f"{label}: reconcile settles pending orders", (r, c["ok"], c["stock"], c["paid"], c["pending"]),
          ({"paid": 1, "failed": 1}, True, 4, 1, 0))


async def main() -> None:
    import asyncpg

    quick = "--quick" in sys.argv
    url = os.environ.get("FS_DB", "postgresql://bench:bench@127.0.0.1:5432/bench")
    pg = await asyncpg.connect(url)
    from db import SCHEMA
    await pg.execute(SCHEMA)
    setups = [("salama", "update", "0", "1")]
    if not quick:
        setups += [("salama", "for_update", "0", "1"), ("salama", "serializable", "0", "1"), ("salama", "update", "1", "1"),
                   ("salama", "update", "0", "2"),
                   ("fastapi", "update", "0", "1"), ("fastapi", "serializable", "0", "1"), ("fastapi", "update", "0", "2")]
    port = 8620
    for fw, strategy, gate, workers in setups:
        label = f"{fw} {strategy}{' +gate' if gate == '1' else ''}{f' {workers} workers' if workers != '1' else ''}"
        env = {"FS_STRATEGY": strategy, "FS_GATE": gate, "WORKERS": workers, "FS_PAY_FAIL_RATE": "0.2",
               "FS_PAY_TIMEOUT_RATE": "0.05", "FS_PAY_TIMEOUT_MS": "200", "FS_PAY_LATENCY_MS": "20"}
        p = start(fw, port, env)
        try:
            await basics(port, label)
            await rush(port, label, stock=60, users=400)
            if strategy == "update" and gate == "0" and workers == "1":
                await crash_recovery(port, label, pg)
        finally:
            stop(p)
        port += 1
    await pg.close()
    bad = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(bad)} passed, {len(bad)} failed")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    asyncio.run(main())
