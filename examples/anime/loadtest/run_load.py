"""Realistic mixed load test for the anime API (needs `oha` on PATH: cargo install oha).

    python loadtest/run_load.py --server salama-workers --python ../../.venv/Scripts/python.exe
    python loadtest/run_load.py --server fastapi --workers 4
    python loadtest/run_load.py --server salama        # one process, threads (best on 3.14t)

Traffic is split into groups that run at the same time, each with its share of connections:

    browse   40%  home page and anime detail pages
    watch    25%  episode page, episode list, comments
    search   15%  text search, genre filters, sorting, paging
    progress 15%  POST /api/me/progress with a login token (the watch page does this every 15 s)
    write     5%  POST a comment

Ids are picked with a bias to popular anime, like real traffic. Results: requests/s, p50/p95/p99
latency, errors, and server CPU / memory (whole process tree). The client runs on the same machine,
so it competes with the server for CPU.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP = HERE.parent
sys.path.insert(0, str(APP))
import auth  # noqa: E402

GROUPS = [("browse", 0.40), ("watch", 0.25), ("search", 0.15), ("progress", 0.15), ("write", 0.05)]
# --mix read: only public reads (what a cache can help with)
READ_GROUPS = [("browse", 0.50), ("watch", 0.30), ("search", 0.20)]
QUERIES = ["one", "titan", "love", "kimetsu", "hero", "sword", "school", "demon", "piece", "academia", "spy", "x",
           "blue", "the", "no", "night", "girl", "world", "season 2", "zero"]
SORTS = ["popularity", "score", "newest", "title"]


# ---------------------------------------------------------------- request lists --------------
def biased(rng: random.Random, items: list, skew: float = 1.6):
    """Items earlier in the list are picked more often (popular first)."""
    return items[min(len(items) - 1, int(len(items) * rng.random() ** skew))]


def build_inputs(db_url: str, base: str, tmp: Path, seed: int = 7) -> dict[str, dict]:
    rng = random.Random(seed)
    if db_url.startswith(("postgres://", "postgresql://")):
        import asyncio

        import asyncpg

        async def q():
            c = await asyncpg.connect(db_url)
            try:
                return ([r[0] for r in await c.fetch("SELECT id FROM anime ORDER BY popularity")],
                        [tuple(r) for r in await c.fetch("SELECT e.id, e.duration_sec FROM episodes e JOIN anime a ON a.id = e.anime_id ORDER BY a.popularity, e.number")],
                        [tuple(r) for r in await c.fetch("SELECT id, username FROM users ORDER BY id")],
                        [r[0] for r in await c.fetch("SELECT name FROM genres")])
            finally:
                await c.close()
        anime, episodes, users, genres = asyncio.run(q())
    else:
        c = sqlite3.connect(db_url)
        anime = [r[0] for r in c.execute("SELECT id FROM anime ORDER BY popularity")]
        episodes = list(c.execute("SELECT e.id, e.duration_sec FROM episodes e JOIN anime a ON a.id = e.anime_id ORDER BY a.popularity, e.number"))
        users = list(c.execute("SELECT id, username FROM users ORDER BY id"))
        genres = [r[0] for r in c.execute("SELECT name FROM genres")]
        c.close()

    n = 20_000
    browse = []
    for _ in range(n):
        browse.append("/api/home" if rng.random() < 0.25 else f"/api/anime/{biased(rng, anime)}")
    watch = []
    for _ in range(n):
        r = rng.random()
        if r < 0.5:
            watch.append(f"/api/episodes/{biased(rng, episodes)[0]}")
        elif r < 0.75:
            watch.append(f"/api/anime/{biased(rng, anime)}/episodes")
        else:
            watch.append(f"/api/episodes/{biased(rng, episodes)[0]}/comments")
    search = []
    for _ in range(n):
        r = rng.random()
        if r < 0.4:
            search.append(f"/api/anime?q={rng.choice(QUERIES).replace(' ', '+')}")
        elif r < 0.8:
            gs = rng.sample(genres, rng.choice([1, 1, 2]))
            search.append("/api/anime?" + "&".join(f"genre={g.replace(' ', '+')}" for g in gs) + f"&sort={rng.choice(SORTS)}")
        else:
            search.append(f"/api/anime?sort={rng.choice(SORTS)}&page={rng.randint(1, 20)}")
    write = [f"/api/episodes/{biased(rng, episodes)[0]}/comments" for _ in range(2000)]
    progress = []
    for _ in range(n):
        eid, dur = biased(rng, episodes)
        progress.append(json.dumps({"episode_id": eid, "position_sec": rng.randrange(dur)}))

    def urls(name: str, paths: list[str]) -> Path:
        p = tmp / f"{name}.txt"
        p.write_text("".join(f"{base}{x}\n" for x in paths))
        return p

    body = tmp / "progress-bodies.txt"
    body.write_text("\n".join(progress) + "\n")
    uid, uname = users[len(users) // 2]
    token = auth.make_token(uid, uname, ttl=86400)
    comment = tmp / "comment.json"
    comment.write_text(json.dumps({"text": "load test comment / ทดสอบโหลด"}))
    hdr_json = ["-H", "Content-Type: application/json", "-H", f"Authorization: Bearer {token}"]
    return {
        "browse": {"args": ["--urls-from-file", str(urls("browse", browse))]},
        "watch": {"args": ["--urls-from-file", str(urls("watch", watch))]},
        "search": {"args": ["--urls-from-file", str(urls("search", search))]},
        "progress": {"args": ["-m", "POST", *hdr_json, "-Z", str(body), f"{base}/api/me/progress"]},
        "write": {"args": ["-m", "POST", *hdr_json, "-D", str(comment), "--urls-from-file", str(urls("write", write))]},
    }


# ---------------------------------------------------------------- server ---------------------
def server_cmd(kind: str, python: str, port: int, workers: int) -> tuple[list[str], dict]:
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    if kind == "fastapi":
        return [python, "-m", "uvicorn", "app_fastapi:app", "--port", str(port), "--workers", str(workers),
                "--log-level", "warning", "--no-access-log", "--http", "httptools"], env
    env["WORKERS"] = str(workers if kind == "salama-workers" else 1)
    return [python, "app_salama.py", str(port)], env


def server_errors(log: Path) -> dict:
    """Exception names in the server log, with counts."""
    import collections
    import re

    text = log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""
    return dict(collections.Counter(re.findall(r"^([A-Za-z_][\w.]*(?:Error|Exception))\b", text, re.M)))


def cache_mode(kind: str) -> str:
    default = "0" if kind == "fastapi" else "1"
    return "on" if os.environ.get("ANIME_CACHE", default) != "0" else "off"


def cache_stats(port: int) -> dict | None:
    """Sum of the cache counters of every server process (asks until each pid answered, or 100 times)."""
    import http.client

    seen = {}
    for _ in range(100):
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request("GET", "/api/_cachestats")
            r = c.getresponse()
            body = r.read()
            c.close()
            if r.status != 200:
                return None
            d = json.loads(body)
            seen[d["pid"]] = d
        except OSError:
            return None
    return {"hits": sum(d["hits"] for d in seen.values()), "misses": sum(d["misses"] for d in seen.values()),
            "processes": len(seen), "entries": sum(d.get("entries", 0) for d in seen.values())}


def wait_up(port: int, proc: subprocess.Popen, timeout: float = 60) -> None:
    import http.client

    end = time.time() + timeout
    while time.time() < end:
        if proc.poll() is not None:
            raise RuntimeError("server exited during start-up")
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            c.request("GET", "/api/home")
            if c.getresponse().status == 200:
                return
        except OSError:
            pass
        time.sleep(0.3)
    raise RuntimeError(f"server on port {port} did not start")


def kill_tree(proc: subprocess.Popen) -> None:
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        import signal

        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    try:
        proc.wait(15)
    except subprocess.TimeoutExpired:
        proc.kill()


# ---------------------------------------------------------------- CPU / memory ---------------
def tree_usage(root: int) -> tuple[float, int]:
    """(CPU seconds, resident bytes) summed over a process and its descendants."""
    if sys.platform == "win32":
        ps = ("Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,KernelModeTime,UserModeTime,"
              "WorkingSetSize | ConvertTo-Json -Compress")
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=60).stdout
        procs = json.loads(out)
        kids: dict[int, list] = {}
        for p in procs:
            kids.setdefault(p["ParentProcessId"], []).append(p)
        by_pid = {p["ProcessId"]: p for p in procs}
        stack, cpu, mem = [root], 0.0, 0
        while stack:
            pid = stack.pop()
            p = by_pid.get(pid)
            if p:
                cpu += (int(p["KernelModeTime"] or 0) + int(p["UserModeTime"] or 0)) / 1e7
                mem += int(p["WorkingSetSize"] or 0)
            stack += [k["ProcessId"] for k in kids.get(pid, [])]
        return cpu, mem
    tick = os.sysconf("SC_CLK_TCK")
    page = os.sysconf("SC_PAGE_SIZE")
    parents: dict[int, list[int]] = {}
    for d in os.listdir("/proc"):
        if d.isdigit():
            try:
                ppid = int(open(f"/proc/{d}/stat").read().rsplit(")", 1)[1].split()[1])
                parents.setdefault(ppid, []).append(int(d))
            except OSError:
                pass
    stack, cpu, mem = [root], 0.0, 0
    while stack:
        pid = stack.pop()
        try:
            f = open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()
            cpu += (int(f[11]) + int(f[12])) / tick
            mem += int(open(f"/proc/{pid}/statm").read().split()[1]) * page
        except OSError:
            pass
        stack += parents.get(pid, [])
    return cpu, mem


# ---------------------------------------------------------------- run ------------------------
def merge_percentiles(results: dict[str, dict]) -> dict[str, float]:
    """Approximate overall percentiles: each group's percentile points, weighted by its request count."""
    qs = [("p10", .10), ("p25", .25), ("p50", .50), ("p75", .75), ("p90", .90), ("p95", .95), ("p99", .99),
          ("p99.9", .999), ("p99.99", .9999)]
    points: list[tuple[float, float]] = []
    for r in results.values():
        n = sum(v for k, v in (r.get("statusCodeDistribution") or {}).items())
        prev = 0.0
        for key, q in qs:
            points.append((r["latencyPercentiles"][key], (q - prev) * n))
            prev = q
    points.sort()
    total = sum(w for _, w in points)
    out, acc, want = {}, 0.0, [("p50", 0.5), ("p95", 0.95), ("p99", 0.99)]
    for lat, w in points:
        acc += w
        while want and acc >= want[0][1] * total * 0.9999:
            out[want.pop(0)[0]] = lat
    return out


def run(args) -> dict:
    db_url = args.db or os.environ.get("ANIME_DB") or str(APP / "anime.db")
    port = args.port
    base = f"http://127.0.0.1:{port}"
    tmp = Path(tempfile.mkdtemp(prefix="anime-load-"))
    inputs = build_inputs(db_url, base, tmp)
    cmd, env = server_cmd(args.server, args.python, port, args.workers)
    env["ANIME_DB"] = db_url
    log = open(tmp / "server.log", "wb")
    proc = subprocess.Popen(cmd, cwd=APP, env=env, stdout=log, stderr=subprocess.STDOUT,
                            start_new_session=sys.platform != "win32")
    try:
        wait_up(port, proc)
        # warm up (connections, caches, pools in every worker)
        subprocess.run(["oha", "--no-tui", "-z", "3s", "-c", str(args.conns), "--urls-from-file",
                        inputs["browse"]["args"][1], "--output-format", "quiet"], capture_output=True)
        mix = READ_GROUPS if args.mix == "read" else GROUPS
        active = [(g, share) for g, share in mix if not args.groups or g in args.groups.split(",")]
        conns = {g: max(1, round(args.conns * share / sum(x for _, x in active))) for g, share in active}
        procs = {}
        cpu0, _ = tree_usage(proc.pid)
        t0 = time.perf_counter()
        for g, _share in active:
            out = tmp / f"{g}.json"
            procs[g] = (subprocess.Popen(["oha", "--no-tui", "-z", f"{args.duration}s", "-c", str(conns[g]),
                                          "--output-format", "json", "-o", str(out), *inputs[g]["args"]],
                                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE), out)
        mem_samples = []

        def sample():
            time.sleep(args.duration / 2)
            mem_samples.append(tree_usage(proc.pid)[1])
        sampler = threading.Thread(target=sample)
        sampler.start()
        for g, (p, _) in procs.items():
            p.wait()
        elapsed = time.perf_counter() - t0
        cpu1, mem_end = tree_usage(proc.pid)
        sampler.join()
        results = {g: json.loads(out.read_text()) for g, (_, out) in procs.items()}
        cache = cache_stats(port)
    finally:
        kill_tree(proc)
        log.close()

    groups = {}
    for g, r in results.items():
        codes = {str(k): v for k, v in (r.get("statusCodeDistribution") or {}).items()}
        ok = sum(v for k, v in codes.items() if k.startswith("2"))
        errors = sum(v for k, v in codes.items() if not k.startswith("2")) + sum(
            v for k, v in (r.get("errorDistribution") or {}).items() if "deadline" not in k)
        lp = r["latencyPercentiles"]
        groups[g] = {"conns": conns[g], "rps": ok / args.duration, "ok": ok, "errors": errors, "codes": codes,
                     "p50_ms": lp["p50"] * 1000, "p95_ms": lp["p95"] * 1000, "p99_ms": lp["p99"] * 1000}
    allp = merge_percentiles(results)
    total_ok = sum(x["ok"] for x in groups.values())
    cores = os.cpu_count() or 1
    summary = {
        "server": args.server, "workers": args.workers if args.server != "salama" else 1,
        "python": subprocess.run([args.python, "-c", "import sys; print(sys.version.split()[0] + ('t' if not getattr(sys, '_is_gil_enabled', lambda: True)() else ''))"],
                                 capture_output=True, text=True).stdout.strip(),
        "db": "postgres" if db_url.startswith("postgres") else "sqlite", "duration_s": args.duration,
        "conns": sum(conns.values()), "rps": total_ok / args.duration,
        "p50_ms": allp.get("p50", 0) * 1000, "p95_ms": allp.get("p95", 0) * 1000, "p99_ms": allp.get("p99", 0) * 1000,
        "errors": sum(x["errors"] for x in groups.values()),
        "server_cpu_pct": 100 * (cpu1 - cpu0) / elapsed / cores, "server_cpu_cores": (cpu1 - cpu0) / elapsed,
        "server_mem_mb": max(mem_samples + [mem_end]) / 2**20,
        "mix": args.mix, "cache": cache_mode(args.server),
        "driver": os.environ.get("ANIME_DRIVER", "asyncpg") if db_url.startswith("postgres") else "sqlite",
        "server_errors": server_errors(tmp / "server.log"),
        "cache_entries": cache.get("entries") if cache else None,
        "cache_hit_pct": (round(100 * cache["hits"] / max(1, cache["hits"] + cache["misses"]), 1)
                          if cache and cache_mode(args.server) == "on" else None),
        "mix_pct": {g: round(100 * x["ok"] / max(1, total_ok), 1) for g, x in groups.items()},
        "groups": groups,
    }
    return summary


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--server", choices=["salama", "salama-workers", "fastapi"], default="salama-workers")
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--workers", type=int, default=os.cpu_count() or 2)
    ap.add_argument("--conns", type=int, default=64)
    ap.add_argument("--duration", type=int, default=20)
    ap.add_argument("--port", type=int, default=8450)
    ap.add_argument("--db", help="database (default: ANIME_DB or anime.db)")
    ap.add_argument("--mix", choices=["site", "read"], default="site",
                    help="site: the five groups (default); read: browse/watch/search only")
    ap.add_argument("--groups", help="only these groups, e.g. browse,watch (default: all five)")
    ap.add_argument("--out", help="append the JSON result to this file")
    args = ap.parse_args()
    s = run(args)
    hit = (f"hit {s['cache_hit_pct']:.1f}% entries {s.get('cache_entries')}" if s.get("cache_hit_pct") is not None
           else "no cache")
    print(f"[{s['mix']} driver={s['driver']} cache={s['cache']} {hit}] server errors: {s['server_errors'] or 'none'}")
    print(f"{s['server']:13} py{s['python']:8} {s['db']:8} workers={s['workers']}  {s['rps']:9,.0f} req/s  "
          f"p50 {s['p50_ms']:6.1f} ms  p95 {s['p95_ms']:6.1f} ms  p99 {s['p99_ms']:6.1f} ms  errors {s['errors']}  "
          f"CPU {s['server_cpu_cores']:.1f} cores  RAM {s['server_mem_mb']:.0f} MB")
    for g, x in s["groups"].items():
        print(f"    {g:9} c={x['conns']:<3} {x['rps']:8,.0f} req/s  p50 {x['p50_ms']:6.1f}  p95 {x['p95_ms']:6.1f}  "
              f"p99 {x['p99_ms']:6.1f} ms  errors {x['errors']}  {x['codes']}")
    if args.out:
        with open(args.out, "a", encoding="utf-8") as f:
            f.write(json.dumps(s) + "\n")


if __name__ == "__main__":
    main()
