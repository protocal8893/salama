"""Long load test: runs loadtest/run_load.py for --minutes and samples the server processes'
memory, handles/file descriptors and threads every --every seconds, to see leaks.

    python loadtest/soak.py --minutes 10 --server salama-workers --workers 4 [run_load options]

Writes the samples and the load result as one JSON line to --out (default loadtest/soak.jsonl)
and prints a small table.
"""
import argparse
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent

ap = argparse.ArgumentParser()
ap.add_argument("--minutes", type=float, default=10)
ap.add_argument("--every", type=float, default=30)
ap.add_argument("--port", type=int, default=8450)
ap.add_argument("--out", default=str(HERE / "soak.jsonl"))
ap.add_argument("--label", default="")
args, rest = ap.parse_known_args()


def server_procs(port: int) -> list[dict]:
    """Every process whose command line serves on `port` (the server, its workers, its children)."""
    if sys.platform == "win32":
        ps = (
            "$all = Get-CimInstance Win32_Process; "
            f"$root = $all | ? {{ $_.CommandLine -match '(app_salama.py {port}|--port {port})' }}; "
            "$ids = @($root.ProcessId); $added = $true; "
            "while ($added) { $added = $false; foreach ($p in $all) { if ($ids -contains $p.ParentProcessId -and -not ($ids -contains $p.ProcessId)) { $ids += $p.ProcessId; $added = $true } } }; "
            "$ids | % { $g = Get-Process -Id $_ -ErrorAction SilentlyContinue; if ($g -and $g.ProcessName -ne 'oha') { "
            "[pscustomobject]@{pid=$g.Id; name=$g.ProcessName; rss=$g.WorkingSet64; priv=$g.PrivateMemorySize64; handles=$g.HandleCount; threads=$g.Threads.Count} } } | ConvertTo-Json -Compress"
        )
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True).stdout.strip()
        if not out:
            return []
        data = json.loads(out)
        return data if isinstance(data, list) else [data]
    rows = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode()
            if f"app_salama.py {port}" not in cmd and f"--port {port}" not in cmd and "multiprocessing" not in cmd:
                continue
            st = dict(line.split(":", 1) for line in Path(f"/proc/{pid}/status").read_text().splitlines() if ":" in line)
            rows.append({"pid": int(pid), "name": st["Name"].strip(), "rss": int(st["VmRSS"].split()[0]) * 1024,
                         "priv": int(st["RssAnon"].split()[0]) * 1024, "handles": len(os.listdir(f"/proc/{pid}/fd")),
                         "threads": int(st["Threads"])})
        except (OSError, KeyError):
            pass
    return rows


samples = []
stop = threading.Event()


def sampler() -> None:
    t0 = time.time()
    while not stop.wait(args.every if samples else 15):
        procs = server_procs(args.port)
        if not procs:
            continue
        samples.append({
            "t": round(time.time() - t0),
            "procs": len(procs),
            "rss_mb": round(sum(p["rss"] for p in procs) / 2**20, 1),
            "private_mb": round(sum(p["priv"] for p in procs) / 2**20, 1),
            "handles": sum(p["handles"] for p in procs),
            "threads": sum(p["threads"] for p in procs),
        })
        s = samples[-1]
        print(f"  t={s['t']:5d}s procs={s['procs']} rss={s['rss_mb']:7.1f}MB private={s['private_mb']:7.1f}MB "
              f"handles={s['handles']:6d} threads={s['threads']:4d}", flush=True)


threading.Thread(target=sampler, daemon=True).start()
tmp = HERE / f"soak-{os.getpid()}.jsonl"
cmd = [sys.executable, str(HERE / "run_load.py"), "--duration", str(int(args.minutes * 60)), "--port", str(args.port),
       "--out", str(tmp), *rest]
print("run:", " ".join(cmd[1:]), flush=True)
subprocess.run(cmd, cwd=HERE.parent)
stop.set()
load = json.loads(tmp.read_text().splitlines()[-1]) if tmp.exists() else {}
tmp.unlink(missing_ok=True)

first, last = (samples[1] if len(samples) > 2 else samples[0]), samples[-1]  # skip the warm-up sample
growth = {k: round(last[k] - first[k], 1) for k in ("rss_mb", "private_mb", "handles", "threads")}
print("growth from the 2nd sample to the last:", growth)
with open(args.out, "a", encoding="utf-8") as f:
    f.write(json.dumps({"label": args.label, "minutes": args.minutes, "argv": rest, "samples": samples,
                        "growth": growth, "load": load}) + "\n")
