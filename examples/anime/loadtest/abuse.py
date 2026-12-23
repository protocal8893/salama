"""Robustness checks against a running server: oversized and malformed input, path traversal,
slow clients, many connections, disconnects, random fuzz. Prints one line per check.

    python loadtest/abuse.py PORT [--pid SERVER_PID]

Every check ends with a health probe: the server must still answer GET /api/health.
"""
import argparse
import json
import os
import random
import socket
import subprocess
import sys
import threading
import time

ap = argparse.ArgumentParser()
ap.add_argument("port", type=int)
ap.add_argument("--pid", type=int, help="server process id, to report its memory")
ap.add_argument("--slow", type=int, default=500, help="slow-client connections")
args = ap.parse_args()
HOST, PORT = "127.0.0.1", args.port
results = []


def rss_mb() -> float | None:
    if not args.pid:
        return None
    if sys.platform == "win32":
        out = subprocess.run(["powershell", "-NoProfile", "-Command",
                              f"(Get-Process -Id {args.pid}).WorkingSet64"], capture_output=True, text=True).stdout
        return int(out.strip() or 0) / 2**20
    with open(f"/proc/{args.pid}/status") as f:
        for line in f:
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024
    return None


def raw(data: bytes, timeout: float = 10, read: bool = True) -> tuple[str, float]:
    """Send raw bytes, return (status line or error, seconds)."""
    t0 = time.perf_counter()
    try:
        s = socket.create_connection((HOST, PORT), timeout=timeout)
        try:
            s.sendall(data)
            if not read:
                return "sent", time.perf_counter() - t0
            buf = b""
            while b"\r\n" not in buf:
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
            line = buf.split(b"\r\n", 1)[0].decode("latin-1") or "(closed, no response)"
            return line, time.perf_counter() - t0
        finally:
            s.close()
    except OSError as e:
        return f"error {type(e).__name__}: {e}", time.perf_counter() - t0


def get(path: str, headers: dict | None = None, method: str = "GET", body: bytes = b"") -> tuple[str, float]:
    h = {"Host": f"{HOST}:{PORT}", "Connection": "close", **(headers or {})}
    if body:
        h["Content-Length"] = str(len(body))
    req = f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in h.items()) + "\r\n"
    return raw(req.encode("latin-1") + body)


def healthy() -> bool:
    status, _ = get("/api/health")
    return " 200 " in status


def check(name: str, status: str, secs: float, note: str = "") -> None:
    ok = healthy()
    mem = rss_mb()
    line = f"{name:44} -> {status[:60]:60} {secs:6.2f}s  server ok={ok}" + (f"  rss={mem:.0f}MB" if mem else "") + (f"  {note}" if note else "")
    print(line, flush=True)
    results.append({"check": name, "status": status, "secs": round(secs, 3), "healthy": ok, "rss_mb": mem, "note": note})


print(f"baseline rss={rss_mb()}MB", flush=True)

# --- size limits ---------------------------------------------------------------------------
for mb in (1, 32, 256):
    body = b'{"username":"' + b"a" * (mb * 2**20) + b'","password":"x"}'
    check(f"POST body {mb} MB", *get("/api/auth/login", {"Content-Type": "application/json"}, "POST", body))
check("deep JSON nesting (200k '[')", *get("/api/auth/login", {"Content-Type": "application/json"}, "POST", b"[" * 200_000))
check("1 MB header value", *get("/api/health", {"X-Big": "a" * 2**20}))
check("2,000 headers", *raw(b"GET /api/health HTTP/1.1\r\nHost: x\r\n" + b"".join(b"X-%d: 1\r\n" % i for i in range(2000)) + b"\r\n"))
check("1 MB URL", *get("/api/anime?q=" + "a" * 2**20))
check("50,000 query params", *get("/api/anime?" + "&".join(f"genre=g{i}" for i in range(50_000))))
check("per_page=100000", *get("/api/anime?per_page=100000"))
check("page=999999999999999999999", *get("/api/anime?page=999999999999999999999"))

# --- malformed ---------------------------------------------------------------------------
for name, data in [
    ("garbage request line", b"\x00\xff\xfe GARBAGE\r\n\r\n"),
    ("bad method", b"FOO /api/health HTTP/1.1\r\nHost: x\r\n\r\n"),
    ("HTTP/0.9 style", b"GET /api/health\r\n\r\n"),
    ("invalid UTF-8 in path", b"GET /api/users/\xc3\x28 HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"),
    ("percent-encoded invalid UTF-8", b"GET /api/users/%C3%28 HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"),
    ("CL + TE (smuggling shape)", b"POST /api/auth/login HTTP/1.1\r\nHost: x\r\nContent-Length: 4\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\nGET /api/me HTTP/1.1\r\nHost: x\r\n\r\n"),
    ("two Content-Length", b"POST /api/auth/login HTTP/1.1\r\nHost: x\r\nContent-Length: 2\r\nContent-Length: 5\r\n\r\n{}"),
    ("negative Content-Length", b"POST /api/auth/login HTTP/1.1\r\nHost: x\r\nContent-Length: -1\r\n\r\n"),
    ("huge Content-Length, no body", b"POST /api/auth/login HTTP/1.1\r\nHost: x\r\nContent-Length: 99999999999\r\nConnection: close\r\n\r\n"),
    ("bad chunk size", b"POST /api/auth/login HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\nZZZ\r\n\r\n"),
    ("JSON body not UTF-8", b"POST /api/auth/login HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: 4\r\nConnection: close\r\n\r\n\xff\xfe{}"),
    ("bearer token garbage", b"GET /api/me HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer a.b.c\r\nConnection: close\r\n\r\n"),
    ("bearer token non-ASCII", "GET /api/me HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer ก.ข.ค\r\nConnection: close\r\n\r\n".encode()),
    ("alg none token", b"GET /api/me HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer eyJhbGciOiJub25lIn0.eyJzdWIiOjEsIm5hbWUiOiJ4IiwiZXhwIjo5OTk5OTk5OTk5fQ.\r\nConnection: close\r\n\r\n"),
]:
    check(name, *raw(data))

# --- static files: traversal and Windows names ----------------------------------------------
for path in ["/../../../../Windows/win.ini", "/..%2f..%2f..%2fWindows/win.ini", "/%2e%2e/%2e%2e/Windows/win.ini",
             "/..%5c..%5c..%5cWindows%5cwin.ini", "/..\\..\\..\\Windows\\win.ini", "/C:/Windows/win.ini",
             "/C:%5cWindows%5cwin.ini", "/index.html::$DATA", "/index.html%3a%3a$DATA", "/CON", "/aux.js", "/NUL.txt",
             "//127.0.0.1/c$/Windows/win.ini", "/%5c%5c127.0.0.1%5cc$%5cWindows%5cwin.ini", "/index.html%00.png",
             "/.%2e/.%2e/app_salama.py", "/../app_salama.py", "/%2e%2e%5capp_salama.py", "/web/../app_salama.py", "/INDEX.HTML",
             "/index.html.", "/index.html%20", "/app.js~"]:
    status, secs = get(path)
    leaked = ""
    if " 200 " in status:
        # a 200 is fine only for the real index/app files; never for files outside web/
        s = socket.create_connection((HOST, PORT), timeout=10)
        s.sendall(f"GET {path} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode("latin-1"))
        data = b""
        while chunk := s.recv(65536):
            data += chunk
        s.close()
        if b"[fonts]" in data or b"for 16-bit app support" in data or b"import salama" in data or b"Salama(" in data:
            leaked = "LEAK: file outside web/ was served"
    check(f"static {path[:40]}", status, secs, leaked)

# --- response cache: no private data -------------------------------------------------------
status, _ = get("/api/genres", {"Authorization": "Bearer x"})
check("cache bypass with Authorization", status, 0, "")

# --- slow clients -----------------------------------------------------------------------------
socks = []
t0 = time.perf_counter()
for _ in range(args.slow):
    try:
        s = socket.create_connection((HOST, PORT), timeout=5)
        s.sendall(b"GET /api/health HTTP/1.1\r\nHost: x\r\n")  # headers never finished
        socks.append(s)
    except OSError:
        break
opened = len(socks)
mid_ok = healthy()
time.sleep(35)
closed = 0
for s in socks:
    try:
        s.settimeout(0.01)
        if s.recv(1) == b"":
            closed += 1
    except socket.timeout:
        pass
    except OSError:
        closed += 1
    s.close()
check(f"slowloris {opened} conns, after 35 s", f"server closed {closed}/{opened}", time.perf_counter() - t0,
      f"answered meanwhile={mid_ok}")

socks = []
for _ in range(min(args.slow, 200)):
    try:
        s = socket.create_connection((HOST, PORT), timeout=5)
        s.sendall(b"POST /api/auth/login HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: 1000000\r\n\r\n{")
        socks.append(s)
    except OSError:
        break
time.sleep(35)
closed = 0
for s in socks:
    try:
        s.settimeout(0.01)
        if s.recv(1) == b"":
            closed += 1
    except socket.timeout:
        pass
    except OSError:
        closed += 1
    s.close()
check(f"slow body {len(socks)} conns, after 35 s", f"server closed {closed}/{len(socks)}", 35)

# --- idle keep-alive connections ------------------------------------------------------------
idle = []
for _ in range(1000):
    try:
        s = socket.create_connection((HOST, PORT), timeout=5)
        idle.append(s)
    except OSError:
        break
check(f"{len(idle)} idle connections open", "opened", 0)
for s in idle:
    s.close()

# --- disconnect mid-request -------------------------------------------------------------------
for _ in range(300):
    raw(b"GET /api/home HTTP/1.1\r\nHost: x\r\n\r\n", read=False)
    raw(b"POST /api/me/progress HTTP/1.1\r\nHost: x\r\nContent-Length: 50\r\n\r\n{\"epi", read=False)
check("600 requests dropped mid-way", "done", 0)

# --- random fuzz ------------------------------------------------------------------------------
rng = random.Random(1)
paths = ["/api/anime", "/api/anime/1", "/api/episodes/1/comments", "/api/users/x", "/api/me/progress",
         "/api/auth/login", "/api/anime/1/reviews", "/", "/api/schedule", "/api/me/watchlist/1"]
statuses: dict = {}
for i in range(3000):
    p = rng.choice(paths)
    if rng.random() < 0.5:
        p += "?" + "&".join(f"{rng.choice(['q', 'page', 'per_page', 'genre', 'sort', 'x'])}="
                            f"{rng.choice(['', '-1', '0', '1e999', 'null', '%00', '%ff', 'a' * rng.randint(1, 300), str(rng.randint(-10**20, 10**20))])}"
                            for _ in range(rng.randint(1, 5)))
    method = rng.choice(["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
    body = rng.choice([b"", b"{}", b"null", b"[]", b'{"rating": 1e400}', b'{"text": "' + os.urandom(20).hex().encode() + b'"}',
                       os.urandom(rng.randint(1, 200)), json.dumps({"episode_id": rng.randint(-5, 10**12), "position_sec": rng.random() * 1e9}).encode()])
    hdr = {"Content-Type": "application/json"}
    if rng.random() < 0.3:
        hdr["Authorization"] = "Bearer " + rng.choice(["", "x", "a.b.c", "eyJ.eyJ.sig", os.urandom(8).hex()])
    status, _ = get(p, hdr, method, body)
    code = status.split(" ")[1] if status.startswith("HTTP/") else status[:30]
    statuses[code] = statuses.get(code, 0) + 1
check("fuzz 3,000 random requests", json.dumps(statuses, sort_keys=True), 0,
      "5xx found!" if any(k.startswith("5") for k in statuses) else "no 5xx")

print(json.dumps({"results": results}), file=open(os.environ.get("ABUSE_OUT", os.devnull), "w"))
