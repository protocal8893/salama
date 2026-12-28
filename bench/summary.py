"""Print results of run_bench.py as tables; on GitHub also in the summary and as notices of the run.

    python bench/summary.py plain.json db.json
"""
import json
import os
import sys
from pathlib import Path

text = []
for name in sys.argv[1:]:
    if not Path(name).exists():
        print(f"::warning::{name} is missing: that part did not finish")
        continue
    data = json.loads(Path(name).read_text())
    rows = [f"### {Path(name).stem}: Python {data['python']}, {data['cores']} CPUs, {data['conns']} connections, "
            f"{data.get('rounds', 1)} x {data['duration']} s", "",
            "| test | server | req/s | lowest to highest | p50 ms | p99 ms | ok |", "|---|---|---:|---:|---:|---:|---:|"]
    for r in sorted(data["results"], key=lambda r: r["scenario"]):
        low, high = r.get("rps_min", r["rps"]), r.get("rps_max", r["rps"])
        rows.append(f"| {r['scenario']} | {r['server']} | {r['rps']:,.0f} | {low:,.0f} to {high:,.0f} | "
                    f"{r['p50_ms']:.2f} | {r['p99_ms']:.2f} | {r['ok_ratio']:.2%} |")
    text.append("\n".join(rows))
    if "GITHUB_ACTIONS" in os.environ:  # %0A is a new line in a notice
        print(f"::notice title={Path(name).stem}::" + "%0A".join(rows).replace("\n", "%0A"))
print("\n\n".join(text))
if "GITHUB_STEP_SUMMARY" in os.environ:
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
        f.write("\n\n".join(text) + "\n")
