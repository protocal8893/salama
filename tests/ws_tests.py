"""WebSocket checks, run by test_app.py (`ws_tests(check, start, call, ROOT)`).

Uses the `websockets` client library (an independent implementation) for the normal cases and a
raw socket for protocol errors it would refuse to produce."""
from __future__ import annotations

import base64
import json
import os
import socket
import struct
import threading
import time

from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect


class Raw:
    """A bare WebSocket client: sends hand-made frames, reads server frames."""

    def __init__(self, sock: socket.socket, head: bytes, rest: bytes):
        self.sock, self.head, self.buf = sock, head, rest

    def sendall(self, data: bytes) -> None:
        self.sock.sendall(data)

    def close(self) -> None:
        self.sock.close()


def raw_open(port: int, path: str, extra: str = "") -> Raw:
    s = socket.create_connection(("127.0.0.1", port), 5)
    key = base64.b64encode(os.urandom(16)).decode()
    s.sendall((f"GET {path} HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n{extra}\r\n").encode())
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = s.recv(4096)
        if not chunk:
            break
        data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    return Raw(s, head, rest)


def raw_frame(op: int, payload: bytes, fin: bool = True, mask: bool = True) -> bytes:
    b0 = (0x80 if fin else 0) | op
    n = len(payload)
    if n < 126:
        hdr = struct.pack("!BB", b0, (0x80 if mask else 0) | n)
    elif n < 65536:
        hdr = struct.pack("!BBH", b0, (0x80 if mask else 0) | 126, n)
    else:
        hdr = struct.pack("!BBQ", b0, (0x80 if mask else 0) | 127, n)
    if not mask:
        return hdr + payload
    m = os.urandom(4)
    return hdr + m + bytes(c ^ m[i & 3] for i, c in enumerate(payload))


def raw_read(r: Raw, timeout: float = 3.0) -> tuple[int, bytes] | None:
    """Reads one server frame: (opcode, payload), or None when the connection ended."""
    r.sock.settimeout(timeout)

    def need(n: int) -> bytes:
        while len(r.buf) < n:
            c = r.sock.recv(65536)
            if not c:
                raise EOFError
            r.buf += c
        out, r.buf = r.buf[:n], r.buf[n:]
        return out

    try:
        b0, b1 = need(2)
        n = b1 & 0x7F
        if n == 126:
            n = struct.unpack("!H", need(2))[0]
        elif n == 127:
            n = struct.unpack("!Q", need(8))[0]
        return b0 & 0x0F, need(n)
    except (EOFError, OSError):
        return None


def close_code(frame) -> int | None:
    if frame is None or frame[0] != 8:
        return None
    return struct.unpack("!H", frame[1][:2])[0] if len(frame[1]) >= 2 else 1005


def ws_tests(check, start, call, ROOT) -> None:
    port = 8341
    p = start(ROOT / "tests" / "app_ws.py", port)
    url = f"ws://127.0.0.1:{port}"
    st = lambda: json.loads(call(port, "/state")[1])  # noqa: E731
    try:
        with connect(url + "/ws/echo") as ws:
            ws.send("hi")
            a = ws.recv(timeout=5)
            ws.send(b"\x00\x01")
            b = ws.recv(timeout=5)
            ws.send("é" * 70000)  # > 64 KB: 8-byte length
            c = ws.recv(timeout=5)
        check("ws: echo text / bytes / large text", (a, b, len(c)), ("echo:hi", b"echo:\x00\x01", 5 + 70000))
        time.sleep(0.2)
        check("ws: handler sees the client's close (1000)", st()["closed"][-1:], [1000])

        with connect(url + "/ws/json?scale=3") as ws:
            ws.send(json.dumps({"n": 7}))
            got = json.loads(ws.recv(timeout=5))
        check("ws: query parameter + receive_json/send_json", got, {"got": {"n": 7}, "scaled": 21})
        s, body = call(port, "/state")
        try:
            connect(url + "/ws/json?scale=abc").close()
            got = "connected"
        except InvalidStatus as e:
            got = e.response.status_code
        check("ws: invalid query parameter refused before the handler (422)", got, 422)

        # rooms: publish from a connection reaches the others, not itself
        a, b, c = (connect(url + "/ws/room/r1") for _ in range(3))
        for w in (a, b, c):
            w.recv(timeout=5)
        a.send("from a")
        got = [b.recv(timeout=5), c.recv(timeout=5)]
        try:
            a.recv(timeout=0.3)
            self_got = True
        except TimeoutError:
            self_got = False
        check("ws: publish reaches the room's other members, not the sender", (got, self_got), (["from a"] * 2, False))
        s, body = call(port, "/publish/r1?text=server", "POST")
        check("ws: publish() from an HTTP route", (json.loads(body)["sent"], a.recv(timeout=5), c.recv(timeout=5)),
              (3, "server", "server"))
        check("ws: topics() counts subscribers", st()["topics"].get("r1"), 3)
        for w in (a, b, c):
            w.close()
        time.sleep(0.3)
        check("ws: closed connections leave their topics", st()["topics"].get("r1"), None)

        for path, want in (("/ws/refuse", 403), ("/ws/never", 403), ("/ws/missing", 404)):
            try:
                connect(url + path).close()
                got = "connected"
            except InvalidStatus as e:
                got = e.response.status_code
            check(f"ws: {path} refused with HTTP {want}", got, want)

        with connect(url + "/ws/fail") as ws:
            ws.send("x")
            try:
                ws.recv(timeout=5)
                got = None
            except ConnectionClosed as e:
                got = e.rcvd.code if e.rcvd else None
        check("ws: handler exception closes with 1011", got, 1011)

        with connect(url + "/ws/bye") as ws:
            first = ws.recv(timeout=5)
            try:
                ws.recv(timeout=5)
                got = None
            except ConnectionClosed as e:
                got = (e.rcvd.code, e.rcvd.reason) if e.rcvd else None
        check("ws: server close code + reason", (first, got), ("bye", (4000, "done")))

        with connect(url + "/ws/proto", subprotocols=["v1.iot"], additional_headers={"X-Tag": "t1"}) as ws:
            check("ws: subprotocol + request headers", (ws.subprotocol, ws.recv(timeout=5)), ("v1.iot", "t1"))

        with connect(url + "/ws/dep", additional_headers={"X-Token": "abc"}) as ws:
            check("ws: Depends() with a header", ws.recv(timeout=5), "ABC")
        try:
            connect(url + "/ws/dep").close()
            got = "connected"
        except InvalidStatus as e:
            got = e.response.status_code
        check("ws: missing header for a dependency -> 422", got, 422)
        s = raw_open(port, "/ws/quiet")
        f = raw_read(s, 3)
        check("ws: idle_timeout also applies with pings off (1001, no ping)", (f[0] if f else None, close_code(f)), (8, 1001))
        s.close()

        with connect(url + "/ws/small", max_size=None) as ws:
            ws.send("a" * 1000)
            ok = ws.recv(timeout=5)
            ws.send("a" * 1001)
            try:
                ws.recv(timeout=5)
                got = None
            except ConnectionClosed as e:
                got = e.rcvd.code if e.rcvd else None
        check("ws: max_message: at the limit ok, over it closes with 1009", (ok, got), ("1000", 1009))

        # fragmented message, ping answered, unmasked frame refused (raw socket)
        s = raw_open(port, "/ws/echo")
        s.sendall(raw_frame(1, b"he", fin=False) + raw_frame(9, b"pp") + raw_frame(0, b"llo"))
        f1, f2 = raw_read(s), raw_read(s)
        check("ws: ping answered with pong; fragments joined", (f1, f2), ((10, b"pp"), (1, b"echo:hello")))
        s.sendall(raw_frame(1, b"x", mask=False))
        check("ws: unmasked client frame closes with 1002", close_code(raw_read(s)), 1002)
        s.close()
        s = raw_open(port, "/ws/echo")
        s.sendall(raw_frame(1, b"\xff\xfe"))
        check("ws: invalid UTF-8 text closes with 1007", close_code(raw_read(s)), 1007)
        s.close()

        s = raw_open(port, "/ws/origin", "Origin: http://evil.example\r\n")
        check("ws: origin not allowed -> 403", s.head.split(b"\r\n")[0], b"HTTP/1.1 403 Forbidden")
        s.close()
        with connect(url + "/ws/origin", origin="http://good.example") as ws:
            check("ws: allowed origin", ws.recv(timeout=5), "ok")
        s = socket.create_connection(("127.0.0.1", port), 5)
        s.sendall(b"GET /ws/echo HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                  b"Sec-WebSocket-Key: AAAAAAAAAAAAAAAAAAAAAA==\r\nSec-WebSocket-Version: 8\r\n\r\n")
        check("ws: wrong version -> 426", s.recv(4096).split(b"\r\n")[0], b"HTTP/1.1 426 Upgrade Required")
        s.close()
        s, _ = call(port, "/ws/echo")
        check("ws: plain GET on a websocket path -> 404", s, 404)
        check("ws: HTTP routes still work beside websockets", call(port, "/plain"), (200, '{"ok":true}'))

        # keepalive: the server pings; a client that never answers anything is closed
        s = raw_open(port, "/ws/idle")
        frames = []
        t0 = time.time()
        while True:
            f = raw_read(s, 3)
            frames.append(f[0] if f else None)
            if f is None or f[0] == 8:
                break
        check("ws: pings sent, then idle client closed with 1001 (~0.5-1 s)",
              (9 in frames, frames[-1], time.time() - t0 < 2.5), (True, 8, True))
        s.close()
        with connect(url + "/ws/idle", ping_interval=None) as ws:  # websockets answers pings itself
            time.sleep(1.2)
            alive = ws.protocol.state.name
        check("ws: a client that answers pings stays connected past idle_timeout", alive, "OPEN")

        # slow consumers
        def slow_read(path: str, pause: float):
            s = raw_open(port, path)
            time.sleep(pause)  # don't read: the queue fills
            got, last, code = 0, None, None
            while True:
                f = raw_read(s, 5)
                if f is None:
                    break
                if f[0] == 8:
                    code = close_code(f)
                    break
                if f[0] == 1:
                    got += 1
                    last = f[1][:8]
                    if f[1] == b"END":
                        break
            s.close()
            return got, last, code

        got, last, _ = slow_read("/ws/firehose/drop", 1.5)
        state = st().get("firehose_drop")
        check("ws: slow='drop': messages dropped, connection kept, END arrives",
              (state[0], state[1] > 0, got < 20001, last), ("done", True, True, b"END"))
        print(f"    (ws: slow='drop' dropped {state[1]} of 20000, delivered {got - 1})")
        got, last, code = slow_read("/ws/firehose/close", 1.5)
        time.sleep(0.2)
        check("ws: slow='close': the slow client is disconnected (1008)", st().get("firehose_close"), ["disconnected", 1008])
        got, last, code = slow_read("/ws/firehose/wait", 1.0)
        check("ws: slow='wait': nothing lost, the sender waited", (got, last, st().get("firehose_wait")),
              (3001, b"END", ["done", 0]))
    finally:
        p.kill()
        p.wait()

    # workers=2: publish() in one worker reaches subscribers in the other (via the master)
    port = 8342
    p = start(ROOT / "tests" / "app_ws.py", port, "2")
    try:
        time.sleep(1.0)
        clients = [connect(f"ws://127.0.0.1:{port}/ws/room/w") for _ in range(12)]
        for c in clients:
            c.recv(timeout=5)
        ok = 0
        for i in range(4):  # several posts: they land on either worker
            call(port, f"/publish/w?text=m{i}", "POST")
            got = []
            for c in clients:
                try:
                    got.append(c.recv(timeout=3))
                except TimeoutError:
                    got.append(None)
            ok += got == [f"m{i}"] * len(clients)
        for c in clients:
            c.close()
        check("ws: workers=2: publish() reaches subscribers in every worker", ok, 4)
    finally:
        p.terminate()
        try:
            p.wait(15)
        except Exception:
            p.kill()
            p.wait()
