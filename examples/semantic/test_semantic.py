"""Tests of the semantic search API on salama and FastAPI, sync and async handlers.

    python test_semantic.py            # quick: the small stand-in model (SEM_MODEL=hash)
    python test_semantic.py --model    # also the real model (Thai and English queries)
"""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
PY = sys.executable
RESULTS = {"passed": 0, "failed": 0}


def check(name: str, got, want) -> None:
    ok = got == want
    RESULTS["passed" if ok else "failed"] += 1
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"\n     got  {got!r}\n     want {want!r}"))


def get(port: int, path: str):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=60) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


def start(fw: str, port: int, env: dict) -> subprocess.Popen:
    env = dict(os.environ, PYTHONUNBUFFERED="1", HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", **env)
    if fw == "salama":
        cmd = [PY, "app_salama.py", str(port)]
    else:
        cmd = [PY, "-m", "uvicorn", "app_fastapi:app", "--port", str(port), "--log-level", "warning"]
    p = subprocess.Popen(cmd, cwd=HERE, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + 420  # the real model takes about a minute to load here
    while time.time() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return p
        except OSError:
            if p.poll() is not None:
                raise SystemExit(f"{fw} server exited with {p.returncode}")
            time.sleep(0.3)
    p.kill()
    raise SystemExit(f"{fw} server did not start")


def q(text: str, **kw) -> str:
    return "/api/search/semantic?" + urllib.parse.urlencode({"q": text, **kw})


def api_tests(fw: str, port: int, label: str) -> None:
    s, b = get(port, "/api/health")
    check(f"{label}: health", (s, b["ok"], b["anime"]), (200, True, 250))
    s, b = get(port, q("Attack on Titan", k=5))
    check(f"{label}: search returns k items, best first",
          (s, len(b["items"]), b["items"] == sorted(b["items"], key=lambda x: -x["similarity"])), (200, 5, True))
    check(f"{label}: an exact title is found first", b["items"][0]["title"], "Shingeki no Kyojin")
    s, b = get(port, q("Attack on Titan", k=3, mode="hybrid"))
    check(f"{label}: hybrid mode", (s, b["mode"], len(b["items"])), (200, "hybrid", 3))
    s, b = get(port, "/api/similar/16498?k=4")
    ids = [x["id"] for x in b["items"]]
    check(f"{label}: similar leaves the anime itself out", (s, len(ids), 16498 in ids), (200, 4, False))
    check(f"{label}: unknown anime -> 404", get(port, "/api/similar/999999999")[0], 404)
    bad = [q(""), q("x", k=0), q("x", k=51), q("x", mode="other"), q("x" * 501), "/api/search/semantic",
           "/api/similar/abc"]
    check(f"{label}: bad input -> 422", [get(port, u)[0] for u in bad], [422] * len(bad))
    check(f"{label}: blank query -> 422", get(port, q("   "))[0], 422)


def model_tests(port: int, label: str) -> None:
    """Meaning, not words: the real model only."""
    def first(text: str) -> str:
        return get(port, q(text, k=3))[1]["items"][0]["title_english"] or ""

    check(f"{label}: English description", first("giant monsters attack humanity behind walls"), "Attack on Titan")
    check(f"{label}: Thai description", first("นักเวทย์หญิงอายุยืนเดินทางหลังจากฮีโร่ตาย"),
          "Frieren: Beyond Journey’s End")


def main() -> None:
    with_model = "--model" in sys.argv or "--model-only" in sys.argv
    port = 8410
    for fw in (() if "--model-only" in sys.argv else ("salama", "fastapi")):
        for handler in ("def", "async"):
            for cache in ("0", "1"):
                label = f"{fw} {handler} cache={cache}"
                p = start(fw, port, {"SEM_MODEL": "hash", "SEM_HANDLER": handler, "SEM_CACHE": cache})
                try:
                    api_tests(fw, port, label)
                    if cache == "1":  # the same answer twice, from the cache the second time
                        check(f"{label}: cached answer is the same", get(port, q("mecha"))[1] == get(port, q("mecha"))[1], True)
                finally:
                    p.terminate()
                    p.wait(10)
                port += 1
    if with_model:
        for fw in ("salama", "fastapi"):
            p = start(fw, port, {"SEM_HANDLER": "def"})
            try:
                model_tests(port, f"{fw} real model")
            finally:
                p.terminate()
                p.wait(10)
            port += 1
    print(f"\n{RESULTS['passed']} passed, {RESULTS['failed']} failed")
    sys.exit(1 if RESULTS["failed"] else 0)


if __name__ == "__main__":
    main()
