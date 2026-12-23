"""N+1 queries: what they cost and what the cures give (needs Postgres with the anime data, and oha).

    python loadtest/nplus1.py [--seconds 8] [--conns 1,32]

For each way of loading the page (nplus1_app.py): queries per request, requests/s and latency.
Every answer is computed from the database: this app has no response cache.

    python loadtest/nplus1.py --site [--conns 8,64]

The anime site itself (app_salama.py, Rust driver, response cache off) with ANIME_BATCH=0 and 1: does
sharing the "does this anime/episode exist" lookups between requests pay? Runs alternate; queries
are counted by Postgres (committed transactions). Saves watch progress for one existing user.
"""
import argparse
import json
import os
import random
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
WAYS = ["loop", "gather", "loader", "children", "sql"]


def get(port: int, path: str):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=60) as r:
        return json.loads(r.read())


def oha(seconds: int, conns: int, *args: str) -> dict:
    r = json.loads(subprocess.run(["oha", "-z", f"{seconds}s", "-w", "-c", str(conns), "--no-tui", "--output-format", "json", *args],
                                  capture_output=True, check=True).stdout)
    done = sum(r["statusCodeDistribution"].values())
    return {"done": done, "rps": done / r["summary"]["total"], "p50": r["latencyPercentiles"]["p50"] * 1000,
            "p99": r["latencyPercentiles"]["p99"] * 1000, "statuses": r["statusCodeDistribution"], "errors": r["errorDistribution"]}


def wait_for(port: int, path: str) -> None:
    for _ in range(100):
        try:
            get(port, path)
            return
        except OSError:
            time.sleep(0.1)
    raise SystemExit("the server did not start")


def site(port: int, seconds: int, conns: list[int]) -> None:
    import asyncio

    from salama import Postgres

    sys.path.insert(0, str(HERE.parent))
    import auth

    dsn = os.environ.get("ANIME_DB", "postgresql://bench:bench@127.0.0.1:5432/anime")

    def ask(method: str, sql: str):
        async def go():
            db = Postgres(dsn, max_size=1)
            try:
                return await getattr(db, method)(sql)
            finally:
                db.close()
        return asyncio.run(go())

    def commits() -> int:
        time.sleep(1.5)  # sessions report their counters when idle, at most once a second
        return ask("fetchval", "SELECT xact_commit FROM pg_stat_database WHERE datname = current_database()")

    rng = random.Random(7)
    anime = [r["id"] for r in ask("fetch", "SELECT id FROM anime ORDER BY popularity LIMIT 1000")]
    episodes = [r["id"] for r in ask("fetch", "SELECT id FROM episodes ORDER BY id LIMIT 5000")]
    user = ask("fetchrow", "SELECT id, username FROM users ORDER BY id LIMIT 1")
    token = auth.make_token(user["id"], user["username"], ttl=86400)
    base = f"http://127.0.0.1:{port}/api"
    with tempfile.TemporaryDirectory() as tmp:
        def lines(name: str, items) -> str:
            p = Path(tmp) / name
            p.write_text("".join(f"{x}\n" for x in items))
            return str(p)
        loads = {
            "episodes": ["--urls-from-file", lines("e", (f"{base}/anime/{rng.choice(anime)}/episodes" for _ in range(5000)))],
            "reviews": ["--urls-from-file", lines("r", (f"{base}/anime/{rng.choice(anime)}/reviews" for _ in range(5000)))],
            "progress": ["-m", "POST", "-H", "Content-Type: application/json", "-H", f"Authorization: Bearer {token}", "-Z",
                         lines("p", (json.dumps({"episode_id": rng.choice(episodes), "position_sec": 60}) for _ in range(5000))), f"{base}/me/progress"],
        }
        got: dict = {}
        for round_ in range(3):
            for batch in (("0", "1") if round_ % 2 == 0 else ("1", "0")):
                env = {**os.environ, "ANIME_DB": dsn, "ANIME_DRIVER": "rust", "ANIME_CACHE": "0", "ANIME_IMAGES": "0", "ANIME_BATCH": batch,
                       "ANIME_SECRET": auth_secret, "WORKERS": "1"}
                server = subprocess.Popen([sys.executable, "app_salama.py", str(port)], cwd=HERE.parent, env=env, stdout=subprocess.DEVNULL)
                try:
                    wait_for(port, "/api/health")
                    for name, args in loads.items():
                        for c in conns:
                            oha(1, c, *args)
                            before = commits()
                            r = oha(seconds, c, *args)
                            r["q"] = (commits() - before) / r["done"]
                            if set(r["statuses"]) != {"200"} or r["errors"]:
                                print("not only 200:", name, c, batch, r["statuses"], r["errors"])
                            got.setdefault((name, c, batch), []).append(r)
                finally:
                    server.kill()
                    server.wait()
    for (name, c, batch), rs in sorted(got.items()):
        med = {k: round(statistics.median(r[k] for r in rs), 2) for k in ("rps", "q", "p50", "p99")}
        print(json.dumps({"path": name, "conns": c, "batch": batch == "1", "rps": med["rps"], "rps_runs": [round(r["rps"]) for r in rs],
                          "queries_per_request": med["q"], "p50_ms": med["p50"], "p99_ms": med["p99"]}), flush=True)


auth_secret = os.environ.setdefault("ANIME_SECRET", "nplus1-load-test-only")  # before auth is imported


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8471)
    ap.add_argument("--seconds", type=int, default=8)
    ap.add_argument("--conns", default="1,32")
    ap.add_argument("--site", action="store_true")
    a = ap.parse_args()
    if a.site:
        return site(a.port, a.seconds, [int(c) for c in a.conns.split(",")])
    server = subprocess.Popen([sys.executable, str(HERE / "nplus1_app.py"), str(a.port)])
    try:
        wait_for(a.port, "/queries")

        def canon(x):  # key order does not matter
            return json.dumps(x, sort_keys=True)
        first = None
        for way in WAYS:
            before = get(a.port, "/queries")
            body = canon(get(a.port, f"/{way}"))
            n = get(a.port, "/queries") - before
            first = first or body
            print(f"{way:9} {n:4} queries for one request   same answer: {body == first}", flush=True)
        for conns in map(int, a.conns.split(",")):
            for way in WAYS:
                url = f"http://127.0.0.1:{a.port}/{way}"
                oha(2, conns, url)  # warm-up
                before = get(a.port, "/queries")
                r = oha(a.seconds, conns, url)
                q = (get(a.port, "/queries") - before) / r["done"]
                print(json.dumps({"way": way, "conns": conns, "rps": round(r["rps"], 1), "queries_per_request": round(q, 2),
                                  "p50_ms": round(r["p50"], 1), "p99_ms": round(r["p99"], 1), "statuses": r["statuses"]}), flush=True)
    finally:
        server.kill()
        server.wait()


if __name__ == "__main__":
    main()
