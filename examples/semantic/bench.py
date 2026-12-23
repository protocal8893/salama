"""Benchmark of the semantic search API: salama vs FastAPI, 3.14 vs 3.14t, def vs async, cache.

    python bench.py model            # model only, no server: queries/s with 1..N threads
    python bench.py server [names]   # each server setup in turn (see SETUPS), oha load, CPU and RAM

Needs oha (cargo install oha). Results are printed and appended to bench-results.jsonl (not in git).
The real model takes 30-60 s to load per process, so the full server run takes about 20 minutes.
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
PY = {"3.14": ROOT / ".venv" / "Scripts" / "python.exe", "3.14t": ROOT / ".venv-ft" / "Scripts" / "python.exe"}
if os.name != "nt":
    PY = {k: Path(str(v).replace("Scripts", "bin").replace("python.exe", "python")) for k, v in PY.items()}
QUERIES = ["อนิเมะเศร้าเรื่องเพื่อนที่จากไป", "giant monsters attack humanity behind walls", "ตลกโรงเรียนมัธยม",
           "a boy who wants to become the pirate king", "หุ่นยนต์ยักษ์สู้กัน", "time travel to save friends"]
QUERY = "/api/search/semantic?" + urllib.parse.urlencode({"q": QUERIES[0], "k": 10})
CONCURRENCY = int(os.environ.get("BENCH_C", "16"))
SECONDS = int(os.environ.get("BENCH_SECONDS", "15"))
OUT = HERE / "bench-results.jsonl"

# name: (framework, python, workers, threads, handler, cache)
SETUPS = {
    "salama-314-w1-def": ("salama", "3.14", 1, 0, "def", "0"),
    "salama-314-w1-async": ("salama", "3.14", 1, 0, "async", "0"),
    "salama-314-w2-def": ("salama", "3.14", 2, 0, "def", "0"),
    "salama-314t-def": ("salama", "3.14t", 1, 8, "def", "0"),
    "salama-314t-async": ("salama", "3.14t", 1, 8, "async", "0"),
    "fastapi-314-w1-def": ("fastapi", "3.14", 1, 0, "def", "0"),
    "fastapi-314-w1-async": ("fastapi", "3.14", 1, 0, "async", "0"),
    "fastapi-314-w2-def": ("fastapi", "3.14", 2, 0, "def", "0"),
    "fastapi-314t-def": ("fastapi", "3.14t", 1, 0, "def", "0"),
    "salama-314-w1-def-cache": ("salama", "3.14", 1, 0, "def", "1"),
    "salama-314t-def-cache": ("salama", "3.14t", 1, 8, "def", "1"),
    "fastapi-314-w1-def-cache": ("fastapi", "3.14", 1, 0, "def", "1"),
}


def tree_stats(pid: int) -> tuple[float, float]:
    """(CPU seconds, working set MB) of a process and its children (Windows: CIM; else psutil)."""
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


def start(name: str, port: int) -> subprocess.Popen:
    fw, py, workers, threads, handler, cache = SETUPS[name]
    env = dict(os.environ, PYTHONUNBUFFERED="1", HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
               SEM_HANDLER=handler, SEM_CACHE=cache, WORKERS=str(workers), THREADS=str(threads))
    if fw == "salama":
        cmd = [str(PY[py]), "app_salama.py", str(port)]
    else:
        cmd = [str(PY[py]), "-m", "uvicorn", "app_fastapi:app", "--port", str(port), "--log-level", "warning",
               "--workers", str(workers), "--no-access-log"]
    p = subprocess.Popen(cmd, cwd=HERE, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    t = time.time()
    while time.time() - t < 600:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5) as r:
                if r.status == 200:
                    # with several workers: until each of them has answered (has loaded the model)
                    pids = set()
                    while len(pids) < workers and time.time() - t < 600:
                        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=120) as h:
                            pids.add(json.load(h)["pid"])
                    for _ in range(workers * 4):
                        urllib.request.urlopen(f"http://127.0.0.1:{port}{QUERY}", timeout=120).read()
                    print(f"  {name}: ready in {time.time() - t:.0f} s", flush=True)
                    return p
        except OSError:
            if p.poll() is not None:
                raise SystemExit(f"{name} exited with {p.returncode}")
            time.sleep(2)
    p.kill()
    raise SystemExit(f"{name} did not start")


def stop(p: subprocess.Popen) -> None:
    if os.name == "nt":  # uvicorn --workers / salama workers: end the whole tree
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
    else:
        p.terminate()
    p.wait(30)


def oha(port: int) -> dict:
    out = subprocess.run(["oha", "-z", f"{SECONDS}s", "-c", str(CONCURRENCY), "--no-tui", "--output-format", "json",
                          f"http://127.0.0.1:{port}{QUERY}"], capture_output=True, text=True).stdout
    d = json.loads(out)
    lat = d["latencyPercentiles"]
    return {"rps": round(d["summary"]["requestsPerSec"], 1), "p50_ms": round(lat["p50"] * 1000, 1),
            "p99_ms": round(lat["p99"] * 1000, 1), "ok": d["statusCodeDistribution"].get("200", 0),
            "errors": sum(v for k, v in d["statusCodeDistribution"].items() if k != "200")
            # requests still running when the time is up are not failures
            + sum(v for k, v in d["errorDistribution"].items() if "deadline" not in k)}


def server(names: list[str]) -> None:
    port = 8450
    for name in names:
        p = start(name, port)
        try:
            before = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}{QUERY}"))["items"]
            cpu0, _ = tree_stats(p.pid)
            t0 = time.time()
            r = oha(port)
            wall = time.time() - t0
            cpu1, mem = tree_stats(p.pid)
            after = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}{QUERY}"))["items"]
            r.update(name=name, cpu_cores=round((cpu1 - cpu0) / wall, 2), ram_mb=round(mem),
                     same_answer_after_load=[x["id"] for x in before] == [x["id"] for x in after],
                     concurrency=CONCURRENCY, seconds=SECONDS)
            print("  " + json.dumps(r, ensure_ascii=False), flush=True)
            with OUT.open("a", encoding="utf-8") as f:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        finally:
            stop(p)
        port += 1
        time.sleep(3)


def model() -> None:
    """Queries/s of the model alone in this process: 1, 2, 4, 8 threads calling encode at once."""
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    import catalog

    ix = catalog.index()
    ix.search(QUERIES[0], 10)
    gil = sys._is_gil_enabled() if hasattr(sys, "_is_gil_enabled") else True
    for n in (1, 2, 4, 8):
        done = [0] * n
        stop_at = time.time() + 8

        def work(i):
            j = 0
            while time.time() < stop_at:
                ix.search(QUERIES[j % len(QUERIES)], 10)
                done[i] += 1
                j += 1

        ts = [threading.Thread(target=work, args=(i,)) for i in range(n)]
        t = time.time()
        for x in ts:
            x.start()
        for x in ts:
            x.join()
        r = {"name": f"model-only {sys.version.split()[0]}{'' if gil else 't'} threads={n}",
             "qps": round(sum(done) / (time.time() - t), 1), "gil": gil}
        print("  " + json.dumps(r), flush=True)
        with OUT.open("a", encoding="utf-8") as f:
            f.write(json.dumps(r) + "\n")


if __name__ == "__main__":
    if sys.argv[1:2] == ["model"]:
        model()
    else:
        server(sys.argv[2:] or list(SETUPS))
