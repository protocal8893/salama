"""Write-heavy load test of POST /api/events (Postgres), salama vs FastAPI.

    python loadtest/run_events.py [setup ...]     (from examples/anime, ANIME_DB=postgresql://...)

For each setup:
  1. load: oha posts batches of 20 events for SECONDS s; req/s, p50/p99, events accepted
  2. slow database: the same load while another session holds a lock on anime_daily for 8 s
     (the writer waits; intake keeps answering from the buffer)
  3. graceful shutdown: Ctrl+C during the load; then the rows in the events table must equal
     the events the server accepted (nothing lost)
Rows actually persisted are counted in Postgres, not taken from the server's word.

Windows: the server runs in a hidden console of its own, so that it can get a real Ctrl+C.
"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
ROOT = HERE.parent.parent
PY = {"3.14": ROOT / ".venv" / "Scripts" / "python.exe", "3.14t": ROOT / ".venv-ft" / "Scripts" / "python.exe"}
URL = os.environ.get("ANIME_DB", "")
SECONDS = int(os.environ.get("EVENTS_SECONDS", "15"))
CONCURRENCY = int(os.environ.get("EVENTS_C", "64"))
PER_REQUEST = 20
OUT = Path(__file__).with_name("results-events.jsonl")
BODY = json.dumps({"events": [{"type": "view", "anime_id": a} for a in (16498, 21, 1535, 20, 11061) * 4]})

# name: (framework, python, workers, driver)
SETUPS = {
    "salama-314-w1-rust": ("salama", "3.14", 1, "rust"),
    "salama-314-w4-rust": ("salama", "3.14", 4, "rust"),
    "salama-314t-w1-rust": ("salama", "3.14t", 1, "rust"),
    "salama-314-w1-asyncpg": ("salama", "3.14", 1, "asyncpg"),
    "fastapi-314-w1": ("fastapi", "3.14", 1, "asyncpg"),
    "fastapi-314-w4": ("fastapi", "3.14", 4, "asyncpg"),
    "fastapi-314t-w1": ("fastapi", "3.14t", 1, "asyncpg"),
}


def sql(query: str):
    import asyncpg

    async def go():
        c = await asyncpg.connect(URL)
        try:
            return await c.fetchval(query)
        finally:
            await c.close()

    return asyncio.run(go())


def hold_lock(seconds: float) -> threading.Thread:
    """Another session locks anime_daily, so the server's batch transactions wait."""
    import asyncpg

    async def go():
        c = await asyncpg.connect(URL)
        try:
            async with c.transaction():
                await c.execute("LOCK TABLE anime_daily IN EXCLUSIVE MODE")
                await asyncio.sleep(seconds)
        finally:
            await c.close()

    t = threading.Thread(target=lambda: asyncio.run(go()))
    t.start()
    return t


def oha(port: int, seconds: int) -> dict:
    out = subprocess.run(["oha", "-z", f"{seconds}s", "-c", str(CONCURRENCY), "--no-tui", "--output-format", "json",
                          "-m", "POST", "-H", "content-type: application/json", "-d", BODY,
                          f"http://127.0.0.1:{port}/api/events"], capture_output=True, text=True).stdout
    d = json.loads(out)
    lat, codes = d["latencyPercentiles"], d["statusCodeDistribution"]
    return {"rps": round(d["summary"]["requestsPerSec"], 1), "p50_ms": round(lat["p50"] * 1000, 2),
            "p99_ms": round(lat["p99"] * 1000, 2), "status": codes,
            "events_per_s": round(codes.get("202", 0) * PER_REQUEST / seconds)}


def start(name: str, port: int, stop_file: Path) -> subprocess.Popen:
    fw, py, workers, driver = SETUPS[name]
    env = dict(os.environ, ANIME_DB=URL, ANIME_DRIVER=driver, PYTHONUNBUFFERED="1", WORKERS=str(workers))
    if fw == "salama":
        cmd = [str(PY[py]), "app_salama.py", str(port)]
    else:
        cmd = [str(PY[py]), "-m", "uvicorn", "app_fastapi:app", "--port", str(port), "--workers", str(workers),
               "--log-level", "warning", "--no-access-log"]
    helper = [str(PY[py]), str(ROOT / "tests" / "ctrlc_helper.py"), str(port), "--ping", "/api/health",
              "--when-file", str(stop_file), "--", *cmd]
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    p = subprocess.Popen(helper, cwd=HERE, env=env, creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=si)
    for _ in range(600):
        try:
            if urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2).status == 200:
                time.sleep(2)  # all workers up
                return p
        except OSError:
            time.sleep(0.2)
    p.kill()
    raise SystemExit(f"{name} did not start")


def run(name: str, port: int) -> dict:
    sql("TRUNCATE events")
    stop_file = Path(tempfile.gettempdir()) / f"salama-events-stop-{port}"
    stop_file.unlink(missing_ok=True)
    p = start(name, port, stop_file)
    try:
        r = {"name": name, "concurrency": CONCURRENCY, "events_per_request": PER_REQUEST}
        r["load"] = oha(port, SECONDS)
        lock = hold_lock(8)
        r["slow_db"] = oha(port, 12)
        lock.join()
        # graceful shutdown in the middle of a burst
        got = {}
        burst = threading.Thread(target=lambda: got.update(oha(port, 6)))
        burst.start()
        time.sleep(3)
        stop_file.write_text("stop")
        burst.join()
        code = p.wait(60)
        persisted = sql("SELECT count(*) FROM events")
        r["shutdown_exit_code"] = code
        r["shutdown_burst"] = got
        r["events_accepted"] = sum(x["status"].get("202", 0) for x in (r["load"], r["slow_db"], got)) * PER_REQUEST
        r["events_persisted"] = persisted
        return r
    finally:
        if p.poll() is None:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
        stop_file.unlink(missing_ok=True)


def main() -> None:
    if not URL.startswith("postgres"):
        raise SystemExit("set ANIME_DB=postgresql://...")
    port = 8470
    for name in sys.argv[1:] or list(SETUPS):
        r = run(name, port)
        print(json.dumps(r, ensure_ascii=False), flush=True)
        with OUT.open("a", encoding="utf-8") as f:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
        port += 1


if __name__ == "__main__":
    main()
