"""Tests for the IoT dashboard, on salama and on FastAPI (the same checks for both).

    python test_iot.py            # both frameworks; with IOT_TEST_DB=postgresql://... also storage
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from websockets.sync.client import connect

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import iot  # noqa: E402

failures = 0


def check(name, got, expected) -> None:
    global failures
    ok = got == expected
    failures += not ok
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"\n   got      {got!r}\n   expected {expected!r}"), flush=True)


def http(port: int, path: str, body=None):
    data = body if isinstance(body, bytes) else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method="POST" if data else "GET",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def reading(d: str, s: int, temp: float, hum: float = 50.0) -> dict:
    return {"d": d, "s": s, "t": time.time() * 1000.0, "temp": temp, "hum": hum}


def logic_tests() -> None:
    check("parse: one reading", iot.parse('{"d":"a","s":1,"t":5,"temp":20.5}'), [("a", 1, 5.0, 20.5, 0.0)])
    for bad, why in (("nope", "not JSON"), ('{"d":"a"}', "fields"), ('{"d":"a","s":99,"t":1,"temp":1}', "site"),
                     ('{"d":"","s":1,"t":1,"temp":1}', "device id"), ('{"d":"a","s":1,"t":1,"temp":"x"}', "number"),
                     ('{"d":"a","s":1,"t":1,"temp":1e999}', "finite")):
        try:
            iot.parse(bad)
            got = "accepted"
        except iot.BadReading:
            got = "refused"
        check(f"parse: refuses bad input ({why})", got, "refused")
    agg = iot.Aggregator(sites=2, window=3, temp_max=50)
    a = agg.add([("x", 0, 1.0, 20.0, 40.0), ("y", 1, 1.0, 30.0, 60.0), ("x", 0, 2.0, 22.0, 42.0)])
    s = agg.summary()
    check("aggregate: per-site count/sums/max", s["sites"], [[2, 42.0, 82.0, 22.0], [1, 30.0, 60.0, 30.0]])
    check("aggregate: devices online", (s["online"], s["devices"], s["total"]), (2, 2, 3))
    check("aggregate: no alert below the limit", a, [])
    a1 = agg.add([("x", 0, 3.0, 55.0, 40.0)])
    a2 = agg.add([("x", 0, 4.0, 56.0, 40.0)])
    agg.add([("x", 0, 5.0, 20.0, 40.0)])
    a3 = agg.add([("x", 0, 6.0, 70.0, 40.0)])
    check("aggregate: alert when crossing the limit, not again while above, again after dropping",
          ([x["temp"] for x in a1], a2, [x["temp"] for x in a3]), ([55.0], [], [70.0]))
    # old buckets leave the window
    for b in agg.buckets[0]:
        b[0] -= 10
    check("aggregate: readings older than the window are not counted", agg.summary()["sites"][0][0], 0)


def app_tests(fw: str, port: int, py: str) -> None:
    env = {**os.environ, "PYTHONUNBUFFERED": "1", "IOT_TICK": "0.1", "IOT_TEMP_MAX": "60", "IOT_SITES": "4"}
    db = os.environ.get("IOT_TEST_DB")
    if db:
        env["IOT_DB"] = db
    if fw == "salama":
        cmd = [py, "app_salama.py", str(port)]
    else:
        cmd = [py, "-m", "uvicorn", "app_fastapi:app", "--port", str(port), "--log-level", "warning"]
    log = open(HERE / f".server-{port}.log", "wb")
    p = subprocess.Popen(cmd, cwd=HERE, env=env, stdout=log, stderr=subprocess.STDOUT)
    try:
        for _ in range(150):
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        url = f"ws://127.0.0.1:{port}"
        tag = f"[{fw}]"
        with connect(url + "/ws/dashboard") as viewer, connect(url + "/ws/dashboard") as viewer2:
            hello = json.loads(viewer.recv(timeout=5))
            viewer2.recv(timeout=5)
            check(f"{tag} viewer gets hello with settings", (hello["type"], hello["sites"], hello["temp_max"]),
                  ("hello", 4, 60.0))
            with connect(url + "/ws/device") as dev:
                dev.send(json.dumps(reading("d1", 0, 21.0)))
                dev.send(json.dumps([reading("d2", 1, 23.0), reading("d3", 1, 25.0)]))
                dev.send("not json")
                check(f"{tag} device: bad message answered with an error, connection kept",
                      "error" in json.loads(dev.recv(timeout=5)), True)
                dev.send(json.dumps(reading("d9", 7, 20.0)))
                check(f"{tag} device: site out of range refused", "site" in json.loads(dev.recv(timeout=5))["error"], True)
                hot = reading("d2", 1, 72.5)
                dev.send(json.dumps(hot))
                # both viewers get the alert at once; summaries keep coming
                seen, alert = set(), None
                t0 = time.time()
                while time.time() - t0 < 3 and not (alert and "summary" in seen):
                    m = json.loads(viewer.recv(timeout=3))
                    seen.add(m["type"])
                    if m["type"] == "alert":
                        alert = m
                check(f"{tag} alert reaches the viewer with the device's timestamp",
                      (alert or {}).get("d"), "d2")
                check(f"{tag} alert keeps the device time (for latency)", (alert or {}).get("t"), hot["t"])
                check(f"{tag} summaries arrive (tick)", "summary" in seen, True)
                got2 = None
                t0 = time.time()
                while time.time() - t0 < 3:
                    m = json.loads(viewer2.recv(timeout=3))
                    if m["type"] == "alert":
                        got2 = m["d"]
                        break
                check(f"{tag} second viewer gets the same alert", got2, "d2")
            s, body = http(port, "/api/ingest", [reading("h1", 3, 30.0), reading("h2", 3, 32.0)])
            check(f"{tag} HTTP ingest", (s, json.loads(body)), (200, {"accepted": 2}))
            s, _ = http(port, "/api/ingest", b"[1,2]")
            check(f"{tag} HTTP ingest: bad readings -> 422", s, 422)
            time.sleep(0.3)
            s, body = http(port, "/api/summary")
            sm = json.loads(body)
            check(f"{tag} summary: per-site counts", [x[0] for x in sm["sites"]], [1, 3, 0, 2])
            check(f"{tag} summary: totals", (sm["total"], sm["alerts"], sm["devices"], sm["rejected"] >= 3),
                  (6, 1, 5, True))
            check(f"{tag} summary: 2 viewers connected", sm["connections"]["viewers"], 2)
            s, body = http(port, "/api/devices/d2")
            check(f"{tag} device's last reading", (s, json.loads(body)["temp"]), (200, 72.5))
            check(f"{tag} unknown device -> 404", http(port, "/api/devices/zzz")[0], 404)
            check(f"{tag} recent alerts", [a["d"] for a in json.loads(http(port, "/api/alerts")[1])], ["d2"])
            with connect(url + "/ws/dashboard") as late:
                check(f"{tag} a viewer joining later gets the recent alerts in hello",
                      [a["d"] for a in json.loads(late.recv(timeout=5))["alerts"]], ["d2"])
        s, body = http(port, "/")
        check(f"{tag} dashboard page", (s, b"<canvas" in body, b"/ws/dashboard" in body), (200, True, True))
        time.sleep(0.5)
        check(f"{tag} viewers that left are gone", json.loads(http(port, "/api/summary")[1])["connections"]["viewers"], 0)
        if db:
            time.sleep(1.5)
            st = json.loads(http(port, "/api/summary")[1])["store"]
            check(f"{tag} readings stored in Postgres (executemany)", (st["written"] >= 6, st["dropped"]), (True, 0))
    finally:
        p.terminate()
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
        log.close()


def main() -> None:
    logic_tests()
    py = sys.executable
    app_tests("salama", 8771, py)
    app_tests("fastapi", 8772, py)
    print("all passed" if not failures else f"{failures} failed")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
