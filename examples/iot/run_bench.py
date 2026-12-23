"""Load tests for the IoT dashboard: many devices sending, many viewers watching.

    python run_bench.py                                  # the default set (takes a while)
    python run_bench.py salama-314t:devices=5000,viewers=1000
    python run_bench.py --storm                          # mass disconnect + reconnect
    python run_bench.py --db                             # also store readings in Postgres

A job is SETUP:key=value,... with keys devices, rate, batch, viewers, slow (never-reading
viewers), mode (ws|http), duration, spike, storm (seconds; 0 = none), frac, db (1: also store
every reading in Postgres, IOT_DB or the local bench database).
Measured by loadgen/target/release/iotload; CPU and memory of the server's process tree are
sampled meanwhile. Results are appended to bench-results.jsonl.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
EXE = ".exe" if os.name == "nt" else ""
LOAD = HERE / "loadgen" / "target" / "release" / f"iotload{EXE}"
BIN_DIR = "Scripts" if os.name == "nt" else "bin"
PY = {"314": ROOT / ".venv" / BIN_DIR / f"python{EXE}", "314t": ROOT / ".venv-ft" / BIN_DIR / f"python{EXE}"}
PORT = 8760

# name: (framework, python, workers)
SETUPS = {
    "salama-314": ("salama", "314", 1),
    "salama-314-w4": ("salama", "314", 4),
    "salama-314t": ("salama", "314t", 1),
    "fastapi-314": ("fastapi", "314", 1),
    "fastapi-314t": ("fastapi", "314t", 1),
}
FRAMEWORKS = ("salama-314", "salama-314-w4", "salama-314t", "fastapi-314", "fastapi-314t")
DEFAULT = (
    # ingest: many devices, a few viewers
    [f"{s}:devices={n},rate=1,viewers=10" for n in (1000, 5000, 10000) for s in FRAMEWORKS]
    # ingest ceiling: fewer devices sending fast
    + [f"{s}:devices=1000,rate=20,viewers=10" for s in FRAMEWORKS]
    + [f"{s}:devices=200,rate=10,batch=50,viewers=10,mode=http" for s in FRAMEWORKS]
    # fan-out: many viewers, alerts at ~10/s
    + [f"{s}:devices=1000,rate=1,spike=0.01,viewers={v}" for v in (1000, 5000) for s in FRAMEWORKS]
    # slow consumers beside normal viewers
    + [f"{s}:devices=1000,rate=1,spike=0.01,viewers=1000,slow=200" for s in FRAMEWORKS]
)
DB = [f"{s}:devices=1000,rate=10,viewers=10,db=1" for s in ("salama-314", "salama-314t", "fastapi-314", "fastapi-314t")]
DB_URL = os.environ.get("IOT_DB", "postgresql://bench:bench@127.0.0.1:5432/bench")
STORM = [f"{s}:devices=5000,rate=1,spike=0.01,viewers=2000,storm=15,frac=0.5,duration=30" for s in FRAMEWORKS]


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


def time_wait() -> int:
    if os.name != "nt":
        return 0
    out = subprocess.run(["powershell", "-NoProfile", "-Command",
                          "(Get-NetTCPConnection -State TimeWait -ErrorAction SilentlyContinue | Measure-Object).Count"],
                         capture_output=True, text=True).stdout.strip()
    return int(out or 0)


def get(path: str) -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}{path}", timeout=10) as r:
        return json.load(r)


def start(name: str, db: bool = False) -> subprocess.Popen:
    fw, py, workers = SETUPS[name]
    env = {**os.environ, "WORKERS": str(workers), "PYTHONUNBUFFERED": "1"}
    env.pop("IOT_DB", None)
    if db:
        env["IOT_DB"] = DB_URL
    if fw == "salama":
        cmd = [str(PY[py]), "app_salama.py", str(PORT)]
    else:
        cmd = [str(PY[py]), "-m", "uvicorn", "app_fastapi:app", "--port", str(PORT), "--log-level", "warning",
               "--ws-max-queue", "64", "--backlog", "8192"]
    log = open(HERE / f".server-{PORT}.log", "wb")
    p = subprocess.Popen(cmd, cwd=HERE, env=env, stdout=log, stderr=subprocess.STDOUT)
    t = time.time()
    while time.time() - t < 60:
        if p.poll() is not None:
            raise RuntimeError(f"server exited with {p.returncode} (see .server-{PORT}.log)")
        try:
            socket.create_connection(("127.0.0.1", PORT), 0.2).close()
            time.sleep(1.0 if workers > 1 else 0.3)
            return p
        except OSError:
            time.sleep(0.2)
    stop(p)
    raise RuntimeError("server did not start")


def stop(p: subprocess.Popen | None) -> None:
    if p is None or p.poll() is not None:
        return
    if os.name == "nt":  # the whole tree (salama workers)
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
    else:
        p.terminate()
    try:
        p.wait(15)
    except subprocess.TimeoutExpired:
        p.kill()


def parse(job: str) -> tuple[str, dict]:
    name, _, rest = job.partition(":")
    opts = {"devices": 1000, "rate": 1.0, "batch": 1, "viewers": 10, "slow": 0, "mode": "ws", "duration": 25,
            "spike": 0.002, "storm": 0, "frac": 0.5, "db": 0}
    for kv in filter(None, rest.split(",")):
        k, v = kv.split("=")
        opts[k] = type(opts[k])(v) if not isinstance(opts[k], float) else float(v)
    return name, opts


def run(job: str) -> dict:
    name, o = parse(job)
    t = time.time()
    # Windows keeps closed connections ~2 min (TIME_WAIT); 8 source addresses give 8x the ports
    while time_wait() > 8000 and time.time() - t < 240:
        time.sleep(5)
    p = start(name, bool(o["db"]))
    try:
        cpu0, ram0 = tree_usage(p.pid)
        peak = {"ram": ram0}
        done = threading.Event()

        def sample():
            while not done.wait(2):
                try:
                    peak["ram"] = max(peak["ram"], tree_usage(p.pid)[1])
                except Exception:
                    pass
        th = threading.Thread(target=sample, daemon=True)
        th.start()
        t0 = time.time()
        args = [str(LOAD), "--port", str(PORT), "--devices", str(o["devices"]), "--rate", str(o["rate"]),
                "--batch", str(o["batch"]), "--mode", o["mode"], "--viewers", str(o["viewers"]),
                "--slow-viewers", str(o["slow"]), "--duration", str(o["duration"]), "--spike", str(o["spike"]),
                "--ramp", "8", "--sources", "8", "--label", name]
        if o["storm"]:
            args += ["--storm-at", str(o["storm"]), "--storm-frac", str(o["frac"])]
        out = subprocess.run(args, capture_output=True, text=True, timeout=o["duration"] + 120)
        wall = time.time() - t0
        done.set()
        th.join()
        cpu1, _ = tree_usage(p.pid)
        lines = out.stdout.strip().splitlines()
        if not lines:
            raise RuntimeError(f"iotload printed nothing: {out.stderr[-500:]}")
        res = json.loads(lines[-1])
        try:
            res["server"] = get("/api/summary")  # with workers: one worker's view
            res["server"].pop("sites", None)
        except Exception as e:
            res["server_error"] = repr(e)
        conns = o["devices"] + o["viewers"] + o["slow"]
        res.update({"setup": name, "job": job, "cpu_s": round(cpu1 - cpu0, 1), "cpu_cores": round((cpu1 - cpu0) / wall, 2),
                    "ram_idle_mb": round(ram0), "ram_peak_mb": round(peak["ram"]),
                    "kb_per_conn": round((peak["ram"] - ram0) * 1024 / max(1, conns), 1), "wall_s": round(wall, 1)})
        return res
    finally:
        stop(p)


def main() -> None:
    jobs = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not jobs:
        jobs = STORM if "--storm" in sys.argv else DB if "--db" in sys.argv else DEFAULT
    for job in jobs:
        print(f"== {job}", flush=True)
        try:
            r = run(job)
        except Exception as e:
            r = {"job": job, "error": repr(e)}
        print(json.dumps(r), flush=True)
        with open(HERE / "bench-results.jsonl", "a") as f:
            f.write(json.dumps(r) + "\n")


if __name__ == "__main__":
    main()
