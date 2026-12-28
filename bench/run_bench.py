"""Benchmark Salama against FastAPI with oha.

Usage:
    python bench/run_bench.py --python .venv/bin/python [--cores 2] [--duration 10] [--conns 64]

Each server is pinned to the first N CPU cores (Linux, via taskset) and oha to the
remaining cores, so the load generator does not steal CPU from the server.
On other systems pinning is skipped; results are then noisier.

Servers compared:
  fastapi-uvicorn : FastAPI + uvicorn (uvloop, httptools), N worker processes
  fastapi-granian : FastAPI + Granian (Rust server), N worker processes
  salama          : Salama, 1 process, N Rust threads
  salama-workers  : Salama, N processes x 1 Rust thread (for Python with the GIL)
  NAME:old        : the same, run with --old-python (another virtualenv, to compare two versions)

--rounds 3 measures everything three times, one server after the other in every round, and keeps the
median, so that a slow moment of the machine does not hit one server only.

Set BENCH_MIDDLEWARE=cors|python to measure middleware cost (both frameworks).
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import socket
import statistics
import subprocess
import tempfile
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent

SCENARIOS = [
    ("plaintext", "GET", "/plaintext", None),
    ("json", "GET", "/json", None),
    ("path+query", "GET", "/users/42?verbose=true", None),
    ("body-validation", "POST", "/items", '{"name":"pen","price":2.5,"quantity":4,"tags":["a","b","c"]}'),
    # Postgres via asyncpg, `async def` handlers + Depends (needs the bench database, see README)
    ("db-single-row", "GET", "/db/4242", None),
    ("db-20-rows", "GET", "/db-top?limit=20", None),
]


def wait_port(port: int, timeout: float = 40.0) -> None:  # cold starts on Windows can exceed 15 s
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f"server on port {port} did not start")


def wait_http(port: int, timeout: float = 30.0) -> None:
    import urllib.request

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=1) as r:
                if r.status == 200:
                    return
        except OSError:
            time.sleep(0.2)
    raise RuntimeError(f"server on port {port} did not answer")


def pin(cmd: list[str], cpus: str | None) -> list[str]:
    if cpus and shutil.which("taskset"):
        return ["taskset", "-c", cpus, *cmd]
    return cmd


def server_cmd(name: str, py: str, port: int, workers: int, py_ver: str = "") -> tuple[list[str], dict]:
    env = dict(os.environ, PYTHONPATH=str(HERE), PYTHONFAULTHANDLER="1")  # a crash prints where it was
    if name == "fastapi-uvicorn":
        return [py, "-m", "uvicorn", "app_fastapi:app", "--port", str(port), "--workers", str(workers),
                "--log-level", "warning", "--no-access-log", "--http", "httptools",
                "--loop", "asyncio" if platform.system() == "Windows" else "uvloop"], env
    if name == "fastapi-granian":
        return [py, "-m", "granian", "--interface", "asgi", "--port", str(port), "--workers", str(workers),
                "--log-level", "warning", "--no-ws", "app_fastapi:app"], env
    if name == "salama-workers":
        env["SALAMA_WORKERS"] = str(workers)
        env["SALAMA_THREADS"] = "1"
        return [py, str(HERE / "app_salama.py"), str(port)], env
    if name == "salama":
        env["SALAMA_THREADS"] = str(workers)
        if "free-threaded" in py_ver:
            env.setdefault("SALAMA_LOOPS", str(workers))
        return [py, str(HERE / "app_salama.py"), str(port)], env
    raise ValueError(name)


def run_oha(method: str, url: str, body: str | None, duration: int, conns: int, cpus: str | None) -> dict:
    cmd = ["oha", "--no-tui", "--output-format", "json", "-z", f"{duration}s", "-c", str(conns), "-m", method]
    if body:
        cmd += ["-d", body, "-T", "application/json"]
    out = subprocess.run(pin(cmd + [url], cpus), capture_output=True, text=True, check=True).stdout
    data = json.loads(out)
    codes = data.get("statusCodeDistribution", {})
    ok = sum(v for k, v in codes.items() if k.startswith("2"))
    total = sum(codes.values()) or 1
    return {
        "rps": data["summary"]["requestsPerSec"],
        "p50_ms": data["latencyPercentiles"]["p50"] * 1000,
        "p99_ms": data["latencyPercentiles"]["p99"] * 1000,
        "ok_ratio": ok / total,
    }


def report(name: str, text: str) -> None:
    """Show what a server that failed had printed (on GitHub also as an error of the run)."""
    print(f"--- {name} failed ---\n{text}", file=sys.stderr, flush=True)
    if "GITHUB_ACTIONS" in os.environ:
        print(f"::error title={name}::" + text.replace("%", "%25").replace("\r", "").replace("\n", "%0A"), flush=True)


def median(runs: list[dict]) -> dict:
    """The median of each number over the rounds, with the lowest and highest speed."""
    out = {k: statistics.median(r[k] for r in runs) if isinstance(v, (int, float)) else v for k, v in runs[0].items()}
    return {**out, "ok_ratio": min(r["ok_ratio"] for r in runs),
            "rps_min": min(r["rps"] for r in runs), "rps_max": max(r["rps"] for r in runs)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--cores", type=int, default=2, help="CPU cores (and workers/threads) for the server")
    ap.add_argument("--duration", type=int, default=10)
    ap.add_argument("--rounds", type=int, default=1, help="measure this many times and keep the median")
    ap.add_argument("--old-python", default=None, help="Python for the servers named NAME:old")
    ap.add_argument("--conns", type=int, default=64)
    ap.add_argument("--servers", default="fastapi-uvicorn,fastapi-granian,salama")
    ap.add_argument("--scenarios", default="", help="comma-separated subset of scenario names")
    ap.add_argument("--client-cpus", default=None, help="override CPU list for oha, e.g. '2'")
    ap.add_argument("--out", default=str(HERE / "results.json"))
    args = ap.parse_args()
    args.python = str(Path(args.python).absolute())
    if args.old_python:
        args.old_python = str(Path(args.old_python).absolute())
    elif ":old" in args.servers:
        ap.error("a server named NAME:old needs --old-python")

    ncpu = os.cpu_count() or 1
    linux = platform.system() == "Linux"
    server_cpus = f"0-{args.cores - 1}" if linux and args.cores < ncpu else None
    client_cpus = args.client_cpus or (f"{args.cores}-{ncpu - 1}" if server_cpus else None)
    scenarios = [sc for sc in SCENARIOS if not args.scenarios or sc[0] in args.scenarios.split(",")]
    py_ver = subprocess.run([args.python, "-c", "import sys;print(sys.version.split()[0], 'free-threaded' if not getattr(sys, '_is_gil_enabled', lambda: True)() else 'GIL')"],
                            capture_output=True, text=True).stdout.strip()
    print(f"middleware={os.environ.get('BENCH_MIDDLEWARE', 'none')} python={py_ver} cores={args.cores} client_cpus={client_cpus} conns={args.conns} duration={args.duration}s pinned={bool(server_cpus)}")

    results, failed = [], []
    servers = args.servers.split(",")
    for i, name in enumerate(servers * args.rounds):
        port = 8100 + i
        kind, _, old = name.partition(":")
        cmd, env = server_cmd(kind, args.old_python if old else args.python, port, args.cores, py_ver)
        # server output goes to a file: an unread pipe can fill up and block the server
        log = tempfile.TemporaryFile()
        proc = subprocess.Popen(pin(cmd, server_cpus), env=env, cwd=HERE, start_new_session=linux,
                                stdout=log, stderr=subprocess.STDOUT)
        try:
            wait_port(port)
            wait_http(port)
            time.sleep(1.0)
            for scen, method, path, body in scenarios:
                url = f"http://127.0.0.1:{port}{path}"
                run_oha(method, url, body, 2, args.conns, client_cpus)  # warm-up
                r = run_oha(method, url, body, args.duration, args.conns, client_cpus)
                if proc.poll() is not None:
                    raise RuntimeError(f"the server stopped during {scen}")
                r.update(server=name, scenario=scen)
                results.append(r)
                print(f"  {name:16} {scen:16} {r['rps']:>10,.0f} req/s  p50 {r['p50_ms']:6.2f} ms  "
                      f"p99 {r['p99_ms']:6.2f} ms  ok {r['ok_ratio']:.0%}", flush=True)
        except Exception as e:  # report it and measure the other servers
            time.sleep(1.0)
            log.seek(0)
            report(name, f"{type(e).__name__}: {e}; exit code {proc.poll()}\n" + log.read().decode(errors="replace")[-12000:])
            failed.append(name)
        finally:
            if platform.system() == "Windows":
                # terminate() is TerminateProcess there: it skips the master's cleanup and
                # leaves uvicorn/granian workers running on the port. Kill the whole tree.
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
            else:
                proc.terminate()  # salama-workers master also stops its workers on SIGTERM
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()

    if args.rounds > 1:
        runs = [[r for r in results if (r["server"], r["scenario"]) == (name, scen)]
                for name in servers for scen, *_ in scenarios]
        results = [median(r) for r in runs if r]
    Path(args.out).write_text(json.dumps({"python": py_ver, "cores": args.cores, "conns": args.conns,
                                          "duration": args.duration, "rounds": args.rounds,
                                          "results": results}, indent=2))

    # Summary table relative to FastAPI + uvicorn

    print("\n| scenario | " + " | ".join(args.servers.split(",")) + " |")
    print("|---|" + "---|" * len(args.servers.split(",")))
    for scen, *_ in scenarios:
        row = {r["server"]: r["rps"] for r in results if r["scenario"] == scen}
        base = row.get("fastapi-uvicorn")
        cells = []
        for s in args.servers.split(","):
            v = row.get(s)
            cells.append(f"{v:,.0f}" + (f" ({v / base:.1f}x)" if base else "") if v else "-")
        print(f"| {scen} | " + " | ".join(cells) + " |")
    if failed:
        sys.exit(f"failed: {', '.join(failed)}")


if __name__ == "__main__":
    main()
