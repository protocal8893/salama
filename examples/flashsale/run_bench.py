"""Flash-sale spike benchmark: 1,000 items, thousands of buyers released at the same moment.

    python run_bench.py                         # every setup below
    python run_bench.py salama-314-w4 fastapi-314-w4 --conns 5000

For each setup: start the server, open a new sale, run loadgen (Rust: opens every connection,
then releases all buyers at once), wait for payments in flight to finish, then check the
invariants in SQL. Results are appended to bench-results.jsonl.
Needs Postgres (FS_DB) and loadgen built: cargo build --release --offline (in loadgen/).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
PY = {"314": ROOT / ".venv" / "Scripts" / "python.exe", "314t": ROOT / ".venv-ft" / "Scripts" / "python.exe"}
LOADGEN = HERE / "loadgen" / "target" / "release" / ("fs-loadgen.exe" if os.name == "nt" else "fs-loadgen")
ADMIN = {"X-Admin-Token": "dev-admin"}
DB_CONNS = 40  # database connections in total for every setup (split between the processes)

# name: (framework, python, workers, strategy, gate)
SETUPS = {
    "salama-314-w1": ("salama", "314", 1, "update", "0"),
    "salama-314-w4": ("salama", "314", 4, "update", "0"),
    "salama-314t": ("salama", "314t", 1, "update", "0"),
    "fastapi-314-w1": ("fastapi", "314", 1, "update", "0"),
    "fastapi-314-w4": ("fastapi", "314", 4, "update", "0"),
    "fastapi-314t": ("fastapi", "314t", 1, "update", "0"),
    "salama-314-w4-for_update": ("salama", "314", 4, "for_update", "0"),
    "salama-314-w4-serializable": ("salama", "314", 4, "serializable", "0"),
    "salama-314-w4-gate": ("salama", "314", 4, "update", "1"),
    "salama-314t-gate": ("salama", "314t", 1, "update", "1"),
    # 2% of payments hang (the charge goes through, the answer never comes): void + refund + resell
    "salama-314-w4-chaos": ("salama", "314", 4, "update", "0"),
    "fastapi-314-w4-chaos": ("fastapi", "314", 4, "update", "0"),
}
# the mock payment provider: 30 ms, 5% declined, a real-world timeout (3 s); no hangs except in *-chaos
PAYMENTS = {"FS_PAY_LATENCY_MS": "30", "FS_PAY_FAIL_RATE": "0.05", "FS_PAY_TIMEOUT_MS": "3000", "FS_PAY_TIMEOUT_RATE": "0"}
CHAOS = {"FS_PAY_TIMEOUT_RATE": "0.02", "FS_PAY_TIMEOUT_MS": "1000"}


def tree_usage(pid: int) -> tuple[float, float]:
    """(CPU seconds, working set MB) of a process and its children."""
    if os.name == "nt":
        ps = ("$all=Get-CimInstance Win32_Process; $ids=@(PID); $n=0; while($n -ne $ids.Count){$n=$ids.Count; "
              "$ids=@($ids + ($all | ? { $ids -contains $_.ParentProcessId } | ForEach-Object ProcessId) | Sort-Object -Unique)}; "
              "$p=$all | ? { $ids -contains $_.ProcessId }; "
              "'{0} {1}' -f (($p | Measure-Object -Sum KernelModeTime).Sum + ($p | Measure-Object -Sum UserModeTime).Sum), "
              "($p | Measure-Object -Sum WorkingSetSize).Sum").replace("PID", str(pid))
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True).stdout.split()
        return int(out[0]) / 1e7, int(out[1]) / 2**20
    import psutil

    p = psutil.Process(pid)
    procs = [p] + p.children(recursive=True)
    return sum(sum(x.cpu_times()[:2]) for x in procs), sum(x.memory_info().rss for x in procs) / 2**20


def http(port: int, method: str, path: str, body: dict | None = None, timeout: float = 30) -> dict:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method, headers={**ADMIN, "Content-Type": "application/json"},
                                 data=json.dumps(body).encode() if body is not None else None)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def start(name: str, port: int) -> subprocess.Popen:
    fw, py, workers, strategy, gate = SETUPS[name]
    env = dict(os.environ, PYTHONUNBUFFERED="1", WORKERS=str(workers), FS_STRATEGY=strategy, FS_GATE=gate,
               FS_POOL=str(DB_CONNS // workers), **{**PAYMENTS, **(CHAOS if name.endswith("-chaos") else {})})
    if fw == "salama":
        cmd = [str(PY[py]), "app_salama.py", str(port)]
    else:
        cmd = [str(PY[py]), "-m", "uvicorn", "app_fastapi:app", "--port", str(port), "--log-level", "warning",
               "--no-access-log", "--backlog", "8192"] + (["--workers", str(workers)] if workers > 1 else [])
    log = open(HERE / f".server-{port}.log", "wb")
    p = subprocess.Popen(cmd, cwd=HERE, env=env, stdout=log, stderr=subprocess.STDOUT)
    seen: set = set()
    t = time.time()
    while time.time() - t < 120:
        try:
            seen.add(http(port, "GET", "/api/health", timeout=2)["pid"])
            if len(seen) >= workers:
                return p
        except OSError:
            if p.poll() is not None:
                raise RuntimeError(Path(log.name).read_text(errors="replace")[-2000:])
            time.sleep(0.2)
    stop(p)
    raise RuntimeError(f"{name} did not start")


def stop(p: subprocess.Popen) -> None:
    if p.poll() is None:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
        else:
            p.terminate()
        p.wait(15)


def run(name: str, port: int, conns: int, users: int, stock: int) -> dict:
    p = start(name, port)
    try:
        http(port, "POST", "/api/admin/reset", {"product_id": 1, "stock": stock, "starts_in": 0})
        time.sleep(1)
        cpu0, _ = tree_usage(p.pid)
        peak = [0.0]
        done = threading.Event()

        def sample():
            while not done.wait(1.0):
                peak[0] = max(peak[0], tree_usage(p.pid)[1])

        threading.Thread(target=sample, daemon=True).start()
        t0 = time.time()
        out = subprocess.run([str(LOADGEN), "--addr", f"127.0.0.1:{port}", "--product", "1", "--conns", str(conns),
                              "--users", str(users), "--dup", "0.1", "--max-secs", "90"], capture_output=True, text=True, timeout=300)
        wall = time.time() - t0
        done.set()
        cpu1, ram = tree_usage(p.pid)
        if out.returncode != 0:
            raise RuntimeError(out.stderr[-2000:])
        r = json.loads(out.stdout.strip().splitlines()[-1])
        # payments still in flight finish within the payment timeout
        for _ in range(60):
            c = http(port, "GET", "/api/admin/check/1")
            if c["pending"] == 0:
                break
            time.sleep(0.5)
        r.update(name=name, stock=stock, conns=conns, cpu_cores=round((cpu1 - cpu0) / wall, 2), ram_mb=round(max(peak[0], ram)),
                 invariants_ok=c["ok"], db_paid=c["paid"], db_failed=c["failed"], db_stock_left=c["stock"],
                 db_pending=c["pending"], rules=c["rules"])
        return r
    finally:
        stop(p)


def main() -> None:
    args = sys.argv[1:]
    conns = int(args[args.index("--conns") + 1]) if "--conns" in args else 2000
    users = int(args[args.index("--users") + 1]) if "--users" in args else 20000
    stock = int(args[args.index("--stock") + 1]) if "--stock" in args else 1000
    names = [a for a in args if a in SETUPS] or list(SETUPS)
    port = 8650
    for name in names:
        try:
            r = run(name, port, conns, users, stock)
        except Exception as e:  # report and go on with the next setup
            r = {"name": name, "error": str(e)[-500:]}
        print(json.dumps(r), flush=True)
        with open(HERE / "bench-results.jsonl", "a") as f:
            f.write(json.dumps(r) + "\n")
        port += 1
        time.sleep(3)


if __name__ == "__main__":
    main()
