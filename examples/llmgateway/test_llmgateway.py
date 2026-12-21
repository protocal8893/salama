"""Tests for the LLM gateway, on veloapi (Python relay and Rust relay) and FastAPI.

    python test_llmgateway.py            # every setup
    python test_llmgateway.py --quick    # veloapi, Rust relay only

Starts the mock LLMs (bench/target/release/mockllm.exe; build it with
`cargo build --release` in bench/) and the gateways itself, and stops them at the end.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
EXE = ".exe" if os.name == "nt" else ""
MOCK = HERE / "bench" / "target" / "release" / f"mockllm{EXE}"
GOOD, BAD = 9180, 9181  # BAD answers 500 to everything
DEAD = 9  # nothing listens there

failures = 0


def check(name: str, got, expected) -> None:
    global failures
    ok = got == expected
    failures += not ok
    print(f"{'PASS' if ok else 'FAIL'} {name}" + ("" if ok else f"\n   got:      {got!r}\n   expected: {expected!r}"))


def wait_port(port: int, proc: subprocess.Popen) -> None:
    for _ in range(200):
        if proc.poll() is not None:
            raise RuntimeError(f"process for port {port} exited with {proc.returncode}")
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f"nothing listens on {port}")


def mock_stats() -> dict:
    return httpx.get(f"http://127.0.0.1:{GOOD}/stats").json()


def sse_tokens(text: str) -> tuple[list[str], bool]:
    toks, done = [], False
    for line in text.split("\n"):
        if line == "data: [DONE]":
            done = True
        elif line.startswith("data: "):
            ev = json.loads(line[6:])
            if "choices" not in ev:
                continue
            c = ev["choices"][0]["delta"].get("content")
            if c is not None:
                toks.append(c)
    return toks, done


def suite(name: str, port: int) -> None:
    base = f"http://127.0.0.1:{port}"
    k1 = {"Authorization": "Bearer k1"}
    req = lambda content, **kw: {"model": "mock", "stream": True, "max_tokens": 20,  # noqa: E731
                                 "messages": [{"role": "user", "content": content}], **kw}
    c = httpx.Client(timeout=30)

    r = c.post(base + "/v1/chat/completions", json=req("hi"))
    check(f"{name}: no key -> 401", (r.status_code, r.json()["error"]["type"]), (401, "invalid_api_key"))
    r = c.post(base + "/v1/chat/completions", json=req("hi"), headers={"Authorization": "Bearer nope"})
    check(f"{name}: wrong key -> 401", r.status_code, 401)
    r = c.post(base + "/v1/chat/completions", json={"messages": []}, headers=k1)
    check(f"{name}: bad body -> 422", r.status_code, 422)

    # a stream, relayed through a closed port and a failing upstream first (fallback)
    t0 = time.monotonic()
    arrivals = []
    with c.stream("POST", base + "/v1/chat/completions", json=req("hello there"), headers=k1) as r:
        text = ""
        for chunk in r.iter_text():
            arrivals.append(time.monotonic() - t0)
            text += chunk
    toks, done = sse_tokens(text)
    check(f"{name}: stream: SSE, 20 tokens, [DONE], via fallback", (r.status_code, r.headers["content-type"].split(";")[0], len(toks), done),
          (200, "text/event-stream", 20, True))
    check(f"{name}: stream: tokens arrive over time (not all at the end)", arrivals[-1] - arrivals[0] > 0.05, True)
    time.sleep(0.2)
    u = c.get(base + "/v1/usage", headers=k1).json()
    check(f"{name}: usage counts tokens", (u["completion_tokens"] >= 20, u["prompt_tokens"] >= 1, u["outcomes"].get("completed", 0) >= 1),
          (True, True, True))

    r = c.post(base + "/v1/chat/completions", json=req("hello", stream=False), headers=k1)
    check(f"{name}: non-stream JSON", (r.status_code, r.json()["object"], r.json()["usage"]["completion_tokens"]),
          (200, "chat.completion", 20))

    with c.stream("POST", base + "/chat", json={"message": "plain please", "max_tokens": 5}, headers=k1) as r:
        text = r.read().decode()
    check(f"{name}: /chat streams plain text", (r.status_code, text), (200, "The answer depends on the"))

    r = c.post(base + "/v1/chat/completions", json=req("FAIL_PLEASE"), headers=k1)
    check(f"{name}: every upstream failing -> 502", r.status_code, 502)

    # stall: the upstream stops sending; the gateway cuts the stream after GW_IDLE (1 s)
    t0 = time.monotonic()
    with c.stream("POST", base + "/v1/chat/completions", json=req("STALL_PLEASE"), headers=k1) as r:
        text = r.read().decode()
    toks, done = sse_tokens(text)
    check(f"{name}: stalled upstream is cut, with an error event", (r.status_code, len(toks), done, time.monotonic() - t0 < 5,
          text.rstrip().endswith('"type":"upstream_error"}}')), (200, 10, False, True, True))

    # the client leaves: the gateway closes its upstream request (the mock counts it as cancelled)
    before = mock_stats()["cancelled"]
    with c.stream("POST", base + "/v1/chat/completions", json=req("long one", max_tokens=100000), headers=k1) as r:
        it = r.iter_bytes()
        next(it)
        next(it)
    deadline = time.time() + 5
    while time.time() < deadline and mock_stats()["cancelled"] == before:
        time.sleep(0.05)
    check(f"{name}: client disconnect cancels the upstream", mock_stats()["cancelled"] - before, 1)
    time.sleep(0.3)
    check(f"{name}: and frees the key's stream slot", c.get(base + "/v1/usage", headers=k1).json()["active"], 0)

    # rate limit: key rl allows 3 requests a minute
    rl = {"Authorization": "Bearer rl"}
    codes = [c.post(base + "/v1/chat/completions", json=req("r", stream=False), headers=rl).status_code for _ in range(4)]
    r = c.post(base + "/v1/chat/completions", json=req("r", stream=False), headers=rl)
    check(f"{name}: rate limit per key -> 429 + Retry-After", (codes, r.status_code, int(r.headers.get("retry-after", 0)) > 0),
          ([200, 200, 200, 429], 429, True))

    # concurrency: key c2 may have 2 streams open
    c2 = {"Authorization": "Bearer c2"}
    s1 = c.stream("POST", base + "/v1/chat/completions", json=req("a", max_tokens=1000), headers=c2)
    s2 = c.stream("POST", base + "/v1/chat/completions", json=req("b", max_tokens=1000), headers=c2)
    r1, r2 = s1.__enter__(), s2.__enter__()
    r3 = c.post(base + "/v1/chat/completions", json=req("c"), headers=c2)
    check(f"{name}: concurrency limit per key", (r1.status_code, r2.status_code, r3.status_code, r3.json()["error"]["type"]),
          (200, 200, 429, "concurrency_limit"))
    s1.__exit__(None, None, None)
    time.sleep(0.5)
    r4 = c.post(base + "/v1/chat/completions", json=req("d", stream=False), headers=c2)
    s2.__exit__(None, None, None)
    check(f"{name}: a closed stream frees its slot", r4.status_code, 200)

    # cache: the same request again is answered from memory, without the upstream
    body = req("cache me", max_tokens=15)
    first = c.post(base + "/v1/chat/completions", json=body, headers=k1)
    time.sleep(0.3)
    n = mock_stats()["requests"]
    second = c.post(base + "/v1/chat/completions", json=body, headers=k1)
    check(f"{name}: cache: same answer, no upstream call, x-cache hit",
          (sse_tokens(second.text), sse_tokens(first.text)[0] != [], mock_stats()["requests"] - n, second.headers.get("x-cache")),
          (sse_tokens(first.text), True, 0, "hit"))

    r = c.get(base + "/admin/stats", headers={"X-Admin-Token": "dev-admin"})
    check(f"{name}: admin stats", (r.status_code, r.json()["keys"]["k1"]["active"]), (200, 0))
    c.close()


def main() -> None:
    quick = "--quick" in sys.argv
    if not MOCK.exists():
        sys.exit(f"build the mock first: cd {HERE / 'bench'} && cargo build --release")
    procs = []
    logs = []

    def spawn(cmd, port, env=None, log=None):
        f = open(HERE / f".server-{port}.log", "w") if log is None else log
        logs.append(f)
        p = subprocess.Popen(cmd, cwd=HERE, env=env, stdout=f, stderr=subprocess.STDOUT)
        procs.append(p)
        wait_port(port, p)
        return p

    try:
        spawn([str(MOCK), "--port", str(GOOD), "--ttft-ms", "30", "--tps", "200", "--tokens", "20"], GOOD)
        spawn([str(MOCK), "--port", str(BAD), "--error-rate", "1"], BAD)
        env = {**os.environ, "LLM_UPSTREAMS": f"http://127.0.0.1:{DEAD},http://127.0.0.1:{BAD},http://127.0.0.1:{GOOD}",
               "GW_KEYS": "k1:1000000:1000,rl:3:10,c2:1000:2", "GW_IDLE": "1", "GW_FIRST_BYTE": "3", "GW_CACHE": "1",
               "PYTHONUNBUFFERED": "1"}
        setups = [("veloapi rust relay", 8781, [sys.executable, "app_velo.py", "8781"], {"GW_MODE": "rust"})]
        if not quick:
            setups += [
                ("veloapi python relay", 8782, [sys.executable, "app_velo.py", "8782"], {"GW_MODE": "python"}),
                ("fastapi", 8783, [sys.executable, "-m", "uvicorn", "app_fastapi:app", "--port", "8783", "--log-level", "warning"], {}),
            ]
        for name, port, cmd, extra in setups:
            p = spawn(cmd, port, {**env, **extra})
            try:
                suite(name, port)
            finally:
                p.terminate()
                p.wait(10)
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
                p.wait(5)
        for f in logs:
            f.close()
    print("all passed" if not failures else f"{failures} failed")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
