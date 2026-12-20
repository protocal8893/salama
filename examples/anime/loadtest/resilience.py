"""Resilience under load against a running anime server:

  1. many connections: oha with --conns connections for 30 s;
  2. Postgres restart: load runs while Postgres is stopped (pg_stop.ps1) for --down seconds and
     started again (pg_start.ps1); prints per-second status codes so you see the errors while it is
     down and whether the server recovers by itself afterwards.

    python loadtest/resilience.py PORT [--conns 1200] [--down 10] [--skip-restart]
"""
import argparse
import collections
import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ap = argparse.ArgumentParser()
ap.add_argument("port", type=int)
ap.add_argument("--conns", type=int, default=1200)
ap.add_argument("--down", type=float, default=10)
ap.add_argument("--skip-restart", action="store_true")
args = ap.parse_args()
base = f"http://127.0.0.1:{args.port}"

# --- 1. many connections ----------------------------------------------------------------------
out = subprocess.run(["oha", "--no-tui", "-z", "30s", "-c", str(args.conns), "--output-format", "json",
                      f"{base}/api/anime?sort=score&page=2"], capture_output=True, text=True)
try:
    r = json.loads(out.stdout)
    print(f"{args.conns} connections, 30 s: {r['summary']['requestsPerSec']:,.0f} req/s, "
          f"p99 {r['latencyPercentiles']['p99'] * 1000:.1f} ms, codes {r['statusCodeDistribution']}, "
          f"errors {r.get('errorDistribution', {})}", flush=True)
except (ValueError, KeyError):
    print("oha failed:", out.stdout[-500:], out.stderr[-500:])

if args.skip_restart:
    sys.exit()

# --- 2. Postgres restart under load -------------------------------------------------------------
stop = threading.Event()
per_sec: dict = collections.defaultdict(collections.Counter)
t0 = time.time()
URLS = ["/api/anime/1", "/api/anime?q=a&page=3", "/api/episodes/5/comments?page=2", "/api/anime/7/reviews"]


def client(i: int) -> None:
    n = 0
    while not stop.is_set():
        u = URLS[(i + n) % len(URLS)] + f"{'&' if '?' in URLS[(i + n) % len(URLS)] else '?'}nocache={i}-{n}"
        n += 1
        sec = int(time.time() - t0)
        try:
            with urllib.request.urlopen(base + u, timeout=40) as resp:
                per_sec[sec][resp.status] += 1
        except urllib.error.HTTPError as e:
            per_sec[sec][e.code] += 1
        except Exception as e:  # noqa: BLE001
            per_sec[sec][type(e).__name__] += 1
            time.sleep(0.05)


threads = [threading.Thread(target=client, args=(i,)) for i in range(16)]
for t in threads:
    t.start()
time.sleep(5)
ps = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File"]
print(f"t={time.time() - t0:.0f}s stopping Postgres", flush=True)
subprocess.run([*ps, str(HERE.parent / "pg_stop.ps1")], capture_output=True)
time.sleep(args.down)
print(f"t={time.time() - t0:.0f}s starting Postgres", flush=True)
subprocess.Popen([*ps, str(HERE.parent / "pg_start.ps1")], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(25)
stop.set()
for t in threads:
    t.join()
for sec in sorted(per_sec):
    print(f"  {sec:3d}s  {dict(per_sec[sec])}")
last = [per_sec[s] for s in sorted(per_sec)[-5:]]
print("recovered:", all(set(c) == {200} for c in last))
