"""Load test: thousands of long streaming answers through the gateway at once.

    python run_bench.py                          # the default set (takes a while)
    python run_bench.py salama-rust-314t:1000      # one setup at one size
    python run_bench.py --storm --stall          # disconnect storm / stalled upstream runs

Each stream: a chat request with stream=true; the mock LLM answers TOKENS tokens at TPS a second
after TTFT_MS (default 1000 tokens at 25/s after 300 ms: 40 s a stream). Measured by
bench/target/release/streamload.exe; CPU and memory of the gateway process tree are sampled while
the streams run. Results are appended to bench-results.jsonl.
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
BIN = HERE / "bench" / "target" / "release"
BIN_DIR = "Scripts" if os.name == "nt" else "bin"
PY = {"314": ROOT / ".venv" / BIN_DIR / f"python{EXE}", "314t": ROOT / ".venv-ft" / BIN_DIR / f"python{EXE}"}
MOCK_PORT, GW_PORT = 9200, 8790
TTFT_MS = int(os.environ.get("TTFT_MS", "300"))
TPS = float(os.environ.get("TPS", "25"))
TOKENS = int(os.environ.get("TOKENS", "1000"))

# name: (framework, python, workers, relay)
SETUPS = {
    "direct": ("mock", None, 0, None),  # no gateway: the mock's own numbers, the baseline
    "salama-rust-314": ("salama", "314", 1, "rust"),
    "salama-rust-314t": ("salama", "314t", 1, "rust"),
    "salama-py-314": ("salama", "314", 1, "python"),
    "salama-py-314-w4": ("salama", "314", 4, "python"),
    "salama-py-314t": ("salama", "314t", 1, "python"),
    "fastapi-314": ("fastapi", "314", 1, "python"),
    "fastapi-314-w4": ("fastapi", "314", 4, "python"),
    "fastapi-314t": ("fastapi", "314t", 1, "python"),
}
DEFAULT = [f"{s}:{n}" for n in (1000, 3000, 5000) for s in SETUPS if s != "fastapi-314-w4"] + ["fastapi-314-w4:400"]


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


def get(port: int, path: str, headers: dict | None = None) -> dict:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=headers or {})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)


def wait_port(port: int, p: subprocess.Popen, seconds: float = 60) -> None:
    t = time.time()
    while time.time() - t < seconds:
        if p.poll() is not None:
            raise RuntimeError(f"exited with {p.returncode} (see .server-{port}.log)")
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            return
        except OSError:
            time.sleep(0.2)
    raise RuntimeError(f"nothing on port {port}")


def spawn(cmd: list, port: int, env: dict | None = None) -> subprocess.Popen:
    log = open(HERE / f".server-{port}.log", "wb")
    p = subprocess.Popen(cmd, cwd=HERE, env=env, stdout=log, stderr=subprocess.STDOUT)
    wait_port(port, p)
    return p


def stop(p: subprocess.Popen | None) -> None:
    if p is None or p.poll() is not None:
        return
    if os.name == "nt":  # the whole tree (uvicorn / salama workers)
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
    else:
        p.terminate()
    try:
        p.wait(15)
    except subprocess.TimeoutExpired:
        p.kill()


def start_gateway(name: str, idle: float = 60) -> subprocess.Popen:
    fw, py, workers, relay = SETUPS[name]
    env = dict(os.environ, PYTHONUNBUFFERED="1", WORKERS=str(workers), GW_MODE=relay, GW_IDLE=str(idle),
               LLM_UPSTREAMS=f"http://127.0.0.1:{MOCK_PORT}", GW_KEYS="k1:100000000:100000")
    if fw == "salama":
        cmd = [str(PY[py]), "app_salama.py", str(GW_PORT)]
    else:
        cmd = [str(PY[py]), "-m", "uvicorn", "app_fastapi:app", "--port", str(GW_PORT), "--log-level", "warning",
               "--no-access-log", "--backlog", "8192", "--timeout-keep-alive", "120"] + (["--workers", str(workers)] if workers > 1 else [])
    p = spawn(cmd, GW_PORT, env)
    t = time.time()
    while time.time() - t < 60:  # every worker up
        try:
            get(GW_PORT, "/health")
            break
        except OSError:
            time.sleep(0.3)
    time.sleep(1.0 if workers > 1 else 0.3)
    return p


def run(name: str, streams: int, storm: float = 0.0, stall: float = 0.0) -> dict:
    # wait for old connections to clear (Windows keeps closed ones in TIME_WAIT ~2 minutes)
    t = time.time()
    while time_wait() > 3000 and time.time() - t < 240:
        time.sleep(5)
    mock = gw = None
    try:
        mock_args = [str(BIN / f"mockllm{EXE}"), "--port", str(MOCK_PORT), "--ttft-ms", str(TTFT_MS), "--tps", str(TPS),
                     "--tokens", str(TOKENS)]
        if stall:
            mock_args += ["--stall-rate", str(stall), "--stall-ms", "600000"]
        mock = spawn(mock_args, MOCK_PORT)
        target = MOCK_PORT
        if SETUPS[name][0] != "mock":
            gw = start_gateway(name, idle=5 if stall else 60)
            target = GW_PORT
        watched = gw or mock
        cpu0, ram0 = tree_usage(watched.pid)
        peak = {"ram": ram0, "at": 0}
        stop_sampling = threading.Event()

        def sample():
            while not stop_sampling.wait(3):
                try:
                    _, ram = tree_usage(watched.pid)
                except Exception:
                    continue
                if ram > peak["ram"]:
                    peak["ram"] = ram
        th = threading.Thread(target=sample, daemon=True)
        th.start()
        t0 = time.time()
        args = [str(BIN / f"streamload{EXE}"), "--port", str(target), "--streams", str(streams), "--key", "k1",
                "--tokens", str(TOKENS), "--ramp", "500", "--timeout", str(TOKENS / TPS * 3 + 60), "--label", name]
        if storm:
            args += ["--disconnect", str(storm), "--disconnect-after", "5"]
        out = subprocess.run(args, capture_output=True, text=True, timeout=TOKENS / TPS * 4 + 300)
        wall = time.time() - t0
        stop_sampling.set()
        th.join()
        cpu1, _ = tree_usage(watched.pid)
        res = json.loads(out.stdout.strip().splitlines()[-1])
        time.sleep(2)
        ms = get(MOCK_PORT, "/stats")
        res.update({
            "setup": name, "streams": streams, "storm": storm, "stall": stall, "ttft_ms_mock": TTFT_MS, "tps": TPS, "tokens_each": TOKENS,
            "cpu_s": round(cpu1 - cpu0, 1), "cpu_cores": round((cpu1 - cpu0) / wall, 2), "ram_idle_mb": round(ram0),
            "ram_peak_mb": round(peak["ram"]), "kb_per_stream": round((peak["ram"] - ram0) * 1024 / max(1, streams), 1),
            "mock": ms, "wall_s": round(wall, 1),
        })
        if gw is not None:
            try:
                st = get(GW_PORT, "/admin/stats", {"X-Admin-Token": "dev-admin"})["keys"]["k1"]
                res["gw_active_after"] = st["active"]
                res["gw_outcomes"] = st["outcomes"]
            except Exception as e:  # workers: this is one worker's view only
                res["gw_stats_error"] = str(e)
        return res
    finally:
        stop(gw)
        stop(mock)


def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    plan = args or DEFAULT
    jobs = [(p.split(":")[0], int(p.split(":")[1]), 0.0, 0.0) for p in plan] if (args or not ({"--storm", "--stall"} & set(sys.argv))) else []
    if "--storm" in sys.argv:
        jobs += [(s, 3000, 0.5, 0.0) for s in ("salama-rust-314t", "salama-py-314t", "salama-py-314", "fastapi-314", "fastapi-314t")]
    if "--stall" in sys.argv:
        jobs += [(s, 1000, 0.0, 0.2) for s in ("salama-rust-314t", "salama-py-314t", "salama-py-314", "fastapi-314", "fastapi-314t")]
    for name, n, storm, stall in jobs:
        print(f"== {name} {n} streams" + (f" storm {storm}" if storm else "") + (f" stall {stall}" if stall else ""), flush=True)
        try:
            r = run(name, n, storm, stall)
        except Exception as e:
            r = {"setup": name, "streams": n, "storm": storm, "stall": stall, "error": repr(e)}
        print(json.dumps(r), flush=True)
        with open(HERE / "bench-results.jsonl", "a") as f:
            f.write(json.dumps(r) + "\n")


if __name__ == "__main__":
    main()
