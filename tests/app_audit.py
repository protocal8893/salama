"""App for the limits and fixes found in the audit. Used by test_app.py.

python tests/app_audit.py PORT
"""
import asyncio
import pathlib
import sys
import tempfile

from pydantic import BaseModel

import time

from salama import DatabaseUnavailable, Depends, HTTPException, Postgres, Salama

app = Salama(max_body_bytes=1000, header_timeout=2, body_timeout=2)
EVENTS: list = []

static = pathlib.Path(tempfile.mkdtemp(prefix="salama-audit-"))
(static / "index.html").write_text("<p>hi</p>")
(static / ".env").write_text("SECRET=1")
(static / ".well-known").mkdir()
(static / ".well-known" / "security.txt").write_text("Contact: x")
(static / "big.json").write_bytes(b"[" + b"1," * (5 * 1024 * 1024) + b"1]")  # 10 MB: streamed, not cached
app.mount_static("/s", str(static))


def tx():
    EVENTS.append("begin")
    try:
        yield "tx"
        EVENTS.append("commit")
    except Exception as e:  # noqa: BLE001
        EVENTS.append(f"rollback:{type(e).__name__}")
        raise


async def atx():
    EVENTS.append("abegin")
    try:
        yield "atx"
        EVENTS.append("acommit")
    except Exception as e:  # noqa: BLE001
        EVENTS.append(f"arollback:{type(e).__name__}")
        raise


class Note(BaseModel):
    a: object = None


@app.post("/echo")
async def echo(data: Note) -> dict:
    return {"ok": True}


@app.get("/dep/ok")
def dep_ok(t: str = Depends(tx)) -> dict:
    return {"t": t}


@app.get("/dep/fail")
def dep_fail(t: str = Depends(tx)) -> dict:
    raise HTTPException(409, "conflict")


@app.get("/adep/fail")
async def adep_fail(t: str = Depends(atx)) -> dict:
    raise HTTPException(409, "conflict")


@app.get("/events")
def events() -> list:
    out = list(EVENTS)
    EVENTS.clear()
    return out


@app.get("/plain")
def plain() -> dict:
    return {"ok": True}


N = {"n": 0}


@app.get("/slowcached", cache=60)
async def slowcached() -> dict:
    N["n"] += 1
    n = N["n"]
    await asyncio.sleep(0.5)
    return {"n": n}


@app.get("/sleepy")
def sleepy() -> dict:
    time.sleep(1.0)  # a blocking call in a def handler
    return {"ok": True}


DOWN = Postgres("postgresql://nobody:x@127.0.0.1:1/none", max_size=2)  # nothing listens on port 1


@app.get("/dbdown")
async def dbdown() -> dict:
    return {"n": await DOWN.fetchval("SELECT 1")}


@app.get("/dbdown-caught")
async def dbdown_caught() -> dict:
    try:
        await DOWN.fetchval("SELECT 1")
    except DatabaseUnavailable as e:
        return {"caught": type(e).__name__}
    return {}


@app.post("/drop")
def drop() -> dict:
    return {"removed": app.cache.invalidate(path="/slowcached")}


if __name__ == "__main__":
    app.add_gzip()
    app.run("127.0.0.1", int(sys.argv[1]), threads=2)
