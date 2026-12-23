"""Load test for the manga site: many readers at once means many large page images.

    python run_bench.py                       # every setup, pages and API
    python run_bench.py salama-314t fastapi-314-w4

Per setup:
  pages-cold  every page once at the reader's width with an empty image cache (conversion cost)
  pages       random pages from the 400-page pool, 64 connections, 20 s (after a warm-up pass)
  chapter     GET /api/chapters/{id} for random chapters (API + DB)
  home        GET /api/home
Results (req/s, MB/s, bytes per page, p50/p99, CPU, RAM) are appended to bench-results.jsonl.
"""
from __future__ import annotations

import json
import os
import random
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
BIN_DIR, EXE = ("Scripts", ".exe") if os.name == "nt" else ("bin", "")
PY = {"314": ROOT / ".venv" / BIN_DIR / f"python{EXE}", "314t": ROOT / ".venv-ft" / BIN_DIR / f"python{EXE}"}
PORT = 8150
DB = os.environ.get("MANGA_DB", str(HERE / "manga.db"))
ACCEPT = "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"  # Chrome's
WIDTH = int(os.environ.get("BENCH_WIDTH", "768"))  # 820 px column on a 1x screen -> ?w=768 ... 1024

SETUPS = {  # name: (framework, python, workers)
    "salama-314t": ("salama", "314t", 1),
    "salama-314-w4": ("salama", "314", 4),
    "fastapi-314-w4": ("fastapi", "314", 4),
    "fastapi-314": ("fastapi", "314", 1),
}


def usage(pid: int) -> tuple[float, float]:
    p = psutil.Process(pid)
    ps = [p] + p.children(recursive=True)
    return sum(sum(x.cpu_times()[:2]) for x in ps), sum(x.memory_info().rss for x in ps) / 2**20


def start(name: str) -> subprocess.Popen:
    fw, py, workers = SETUPS[name]
    env = dict(os.environ, MANGA_DB=DB, MANGA_REMOTE_COVERS="0", WORKERS=str(workers), PYTHONUNBUFFERED="1")
    if fw == "salama":
        env.pop("MANGA_IMAGES", None)
        cmd = [str(PY[py]), "app_salama.py", str(PORT)]
    else:
        cmd = [str(PY[py]), "-m", "uvicorn", "app_fastapi:app", "--port", str(PORT), "--log-level", "warning",
               "--no-access-log", "--backlog", "4096"] + (["--workers", str(workers)] if workers > 1 else [])
    p = subprocess.Popen(cmd, cwd=HERE, env=env, stdout=open(HERE / f".server-{PORT}.log", "wb"), stderr=subprocess.STDOUT)
    t = time.time()
    while time.time() - t < 60:
        try:
            socket.create_connection(("127.0.0.1", PORT), 0.2).close()
            time.sleep(2 if workers > 1 else 0.5)
            return p
        except OSError:
            time.sleep(0.2)
    p.kill()
    raise RuntimeError("server did not start")


def oha(url: str, conns: int, seconds: int | None = None, n: int | None = None, regex: bool = True, headers=()) -> dict:
    args = ["oha", "--no-tui", "--output-format", "json", "-c", str(conns)]
    args += ["-z", f"{seconds}s"] if seconds else ["-n", str(n)]
    if regex:
        args.append("--rand-regex-url")
    for h in headers:
        args += ["-H", h]
    out = subprocess.run(args + [url], capture_output=True, text=True, timeout=(seconds or 300) + 120)
    d = json.loads(out.stdout)
    s = d["summary"]
    lat = d.get("latencyPercentiles") or {}
    codes = d.get("statusCodeDistribution", {})
    return {"rps": round(s["requestsPerSec"]), "mb_s": round(s.get("sizePerSec", 0) / 1e6, 1),
            "bytes_avg": round(s.get("sizePerRequest") or 0), "p50_ms": round((lat.get("p50") or 0) * 1000, 1),
            "p99_ms": round((lat.get("p99") or 0) * 1000, 1), "codes": codes, "errors": d.get("errorDistribution", {})}


def run(name: str) -> list[dict]:
    fw = SETUPS[name][0]
    shutil.rmtree(HERE / ".image-cache", ignore_errors=True)
    p = start(name)
    base = f"http://127.0.0.1:{PORT}"
    pages_url = (f"{base}/pages/p0[0-3][0-9][0-9][.]jpg[?]w={WIDTH}" if fw == "salama" else f"{base}/static/pages/p0[0-3][0-9][0-9][.]jpg")
    max_ch = int(subprocess.run([sys.executable, "-c", "import sqlite3,sys;print(sqlite3.connect(sys.argv[1]).execute('select max(id) from chapters').fetchone()[0])", DB],
                                capture_output=True, text=True).stdout.strip() or 1000) if not DB.startswith("postgres") else 20000
    out = []
    try:
        hdr = [f"Accept: {ACCEPT}"]
        # pages-cold: request every page once, 8 at a time, with an empty cache
        t0 = time.time()
        c0, _ = usage(p.pid)
        urls = [(f"/pages/p{i:04d}.jpg?w={WIDTH}" if fw == "salama" else f"/static/pages/p{i:04d}.jpg") for i in range(400)]
        sizes = []
        lock = threading.Lock()

        def fetch_all(part):
            import http.client
            c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=60)
            for u in part:
                c.request("GET", u, headers={"Accept": ACCEPT})
                r = c.getresponse()
                b = r.read()
                with lock:
                    sizes.append((len(b), r.getheader("content-type")))
            c.close()
        ths = [threading.Thread(target=fetch_all, args=(urls[k::8],)) for k in range(8)]
        [t.start() for t in ths]
        [t.join() for t in ths]
        wall = time.time() - t0
        c1, ram = usage(p.pid)
        types = {}
        for _, ct in sizes:
            types[ct] = types.get(ct, 0) + 1
        out.append({"setup": name, "test": "pages-cold", "seconds": round(wall, 2), "pages_s": round(400 / wall, 1),
                    "bytes_avg": round(sum(s for s, _ in sizes) / len(sizes)), "types": types, "cpu_s": round(c1 - c0, 1), "ram_mb": round(ram)})
        print(json.dumps(out[-1]), flush=True)
        if fw == "salama":  # let the background AVIF conversions finish, then one more pass to load them
            time.sleep(5)
            for _ in range(60):
                time.sleep(5)
                c_a, _ = usage(p.pid)
                time.sleep(2)
                c_b, _ = usage(p.pid)
                if c_b - c_a < 0.2:
                    break
            oha(pages_url, 8, n=2000, headers=hdr)
        for test, url, conns, h in (("pages", pages_url, 64, hdr),
                                    ("chapter", f"{base}/api/chapters/[1-9][0-9]{{0,3}}", 64, ()),
                                    ("home", f"{base}/api/home", 64, ())):
            c0, _ = usage(p.pid)
            r = oha(url, conns, seconds=20, headers=h, regex=test != "home")
            c1, ram = usage(p.pid)
            r.update({"setup": name, "test": test, "conns": conns, "cpu_cores": round((c1 - c0) / 20, 2), "ram_mb": round(ram)})
            out.append(r)
            print(json.dumps(r), flush=True)
    finally:
        p.terminate()
        try:
            p.wait(15)
        except subprocess.TimeoutExpired:
            p.kill()
    return out


def main() -> None:
    names = [a for a in sys.argv[1:] if not a.startswith("-")] or list(SETUPS)
    for name in names:
        print(f"== {name}", flush=True)
        try:
            res = run(name)
        except Exception as e:  # noqa: BLE001
            res = [{"setup": name, "error": repr(e)}]
            print(res, flush=True)
        with open(HERE / "bench-results.jsonl", "a") as f:
            for r in res:
                f.write(json.dumps(r) + "\n")


if __name__ == "__main__":
    main()
