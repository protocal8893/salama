"""Test an app without starting a server yourself, as with `fastapi.testclient` (needs httpx):

    from salama.testclient import TestClient
    from main import app

    client = TestClient(app)

    def test_hello():
        assert client.get("/").json() == {"message": "Hello!"}

The app runs in this process, behind the real Rust server on a free local port, so tests see
exactly what users get. It starts at the first request; `with TestClient(app) as client:` also
runs the shutdown code at the end of the block. Changing `app.dependency_overrides` restarts it.
A request returns once its background tasks are done, or after `timeout`.

    with client.websocket_connect("/ws") as ws:
        ws.send_text("hi")
        assert ws.receive_text() == "hi"
"""
from __future__ import annotations

import atexit
import base64
import http.client
import json
import os
import socket
import struct
import threading
import time
from typing import Any

try:
    import httpx
except ImportError:
    raise ImportError("salama.testclient needs httpx: pip install httpx") from None

import salama

from . import WebSocketDisconnect, _WS_WATCH, _listen, salama_core

# without an expiry: httpcore reads that time twice, and on free-threaded Python another thread that uses the same client
# can clear it in between (TypeError: '>' not supported between 'float' and 'NoneType')
_LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=None)

__all__ = ["TestClient", "WebSocketDenialResponse", "WebSocketTestSession"]


class _Server:
    def __init__(self, app):
        self.stop_handle = salama_core.StopHandle()
        self.error: BaseException | None = None
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        ready = threading.Event()

        def on_ready():
            _listen(self.sock, "127.0.0.1", self.port)
            ready.set()
            return self.sock

        def run() -> None:
            try:
                app._serve("127.0.0.1", self.port, 2, 1, on_ready, stop=self.stop_handle)
            except BaseException as e:  # noqa: BLE001  raised in the test's thread, below
                self.error = e
            finally:
                ready.set()

        app._check_middleware()
        self.thread = threading.Thread(target=run, name="salama-testclient", daemon=True)
        self.thread.start()
        ready.wait()
        if self.error is not None:
            self.sock.close()
            raise self.error

    def stop(self) -> None:
        self.stop_handle.stop()
        self.thread.join(20)
        try:  # lets the thread that waits in accept() (Windows) see that the server is gone
            socket.create_connection(("127.0.0.1", self.port), 0.2).close()
        except OSError:
            pass


class TestClient(httpx.Client):
    __test__ = False  # not a test class, whatever pytest thinks of its name

    def __init__(self, app, base_url: str = "http://testserver", *, headers: dict | None = None,
                 cookies: dict | None = None, follow_redirects: bool = True, timeout: float = 30.0, **_ignored):
        self.app = app
        self._server: _Server | None = None
        self._overrides: list = []
        if salama._WATCHED_TASKS is None:
            salama._WATCHED_TASKS = set()
        super().__init__(headers={"user-agent": "testclient", **(headers or {})}, cookies=cookies,
                         base_url=base_url, follow_redirects=follow_redirects, timeout=timeout,
                         transport=_Transport(self), trust_env=False)
        atexit.register(self._stop)

    def send(self, request: httpx.Request, *, stream: bool = False, **kw: Any) -> httpx.Response:
        r = super().send(request, stream=stream, **kw)
        if not stream:  # the tasks were started before the answer was sent
            limit = self.timeout.read
            end = None if limit is None else time.monotonic() + limit
            for done in list(salama._WATCHED_TASKS):
                done.wait(None if end is None else max(0.0, end - time.monotonic()))
        return r

    def _port(self) -> int:
        if self._server is not None and self._overrides != self.app._overrides():
            self._stop()
        if self._server is None:
            self._overrides = self.app._overrides()
            self.app.cache.clear()
            self._server = _Server(self.app)
        return self._server.port

    def _stop(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.stop()

    def __enter__(self):
        super().__enter__()
        self._port()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        super().close()
        self._stop()
        atexit.unregister(self._stop)

    def websocket_connect(self, url: str, subprotocols: list[str] | None = None, *, params: Any = None,
                          headers: dict | None = None, cookies: dict | None = None, **_ignored) -> "WebSocketTestSession":
        """`with client.websocket_connect("/ws") as ws:` then ws.send_text / send_bytes / send_json,
        ws.receive_text / receive_bytes / receive_json and ws.close. A refused or closed connection
        raises WebSocketDisconnect (with .code); waiting longer than the client's timeout, TimeoutError."""
        request = self.build_request("GET", url, params=params, headers=headers, cookies=cookies)
        return WebSocketTestSession(self, request, list(subprotocols or []))


class WebSocketDenialResponse(httpx.Response, WebSocketDisconnect):
    """The app answered the WebSocket request with an HTTP error instead (its status_code, json()...)."""

    code = 1006
    reason = ""


class _Watch:
    """Filled in by the app for one test connection: a refusal's close code never reaches a client."""

    def __init__(self) -> None:
        self.closed: tuple[int, str] | None = None
        self.done = threading.Event()


class WebSocketTestSession:
    """A real WebSocket connection to the test server."""

    def __init__(self, client: TestClient, request: httpx.Request, subprotocols: list[str]):
        self._client, self._request, self._subprotocols = client, request, subprotocols
        self._timeout = client.timeout.read
        self._key = base64.b64encode(os.urandom(16)).decode()
        self._watch = _Watch()
        self._sock: socket.socket | None = None
        self._closing = False
        self._end: tuple[int, str] | None = None
        self.accepted_subprotocol: str | None = None
        self.extra_headers: list[tuple[bytes, bytes]] = []

    def __enter__(self) -> "WebSocketTestSession":
        port = self._client._port()
        _WS_WATCH[self._key] = self._watch
        try:
            self._sock = socket.create_connection(("127.0.0.1", port), self._timeout)
            self._in = self._sock.makefile("rb")
            self._handshake()
        except BaseException:
            self._drop()
            raise
        return self

    def _handshake(self) -> None:
        r = self._request
        own = {b"connection": b"Upgrade", b"upgrade": b"websocket", b"sec-websocket-version": b"13",
               b"sec-websocket-key": self._key.encode()}
        if self._subprotocols:
            own[b"sec-websocket-protocol"] = ", ".join(self._subprotocols).encode()
        lines = [(k, v) for k, v in r.headers.raw if k.lower() not in own] + list(own.items())
        self._sock.sendall(b"GET " + r.url.raw_path + b" HTTP/1.1\r\n" + b"".join(b"%s: %s\r\n" % kv for kv in lines) + b"\r\n")
        try:
            status = int(self._in.readline().split()[1])
            headers = http.client.parse_headers(self._in).items()
        except TimeoutError:
            raise TimeoutError(f"{r.url.path}: the handler did not accept() the WebSocket within {self._timeout} s") from None
        except IndexError:
            raise WebSocketDisconnect(1006, "the server closed the connection") from None
        if status != 101:
            length = dict((k.lower(), v) for k, v in headers).get("content-length")
            body = self._in.read(int(length) if length else -1)
            if status == 403 and self._watch.closed:
                raise WebSocketDisconnect(*self._watch.closed)
            raise WebSocketDenialResponse(status, headers=headers, content=body, request=r)
        reply = httpx.Response(status, headers=headers, request=r)
        self._client.cookies.extract_cookies(reply)
        self.accepted_subprotocol = reply.headers.get("sec-websocket-protocol")
        standard = (b"connection", b"upgrade", b"sec-websocket-accept", b"sec-websocket-protocol", b"date")
        self.extra_headers = [(k.lower(), v) for k, v in reply.headers.raw if k.lower() not in standard]

    def __exit__(self, *exc: Any) -> None:
        try:
            if self._end is None:
                self.close(1000)
                self._sock.settimeout(5)
                while self._end is None:
                    self._message()
            self._watch.done.wait(2)  # what the handler does after the disconnect is done when the block ends
        except OSError:
            pass
        finally:
            self._drop()

    def _drop(self) -> None:
        _WS_WATCH.pop(self._key, None)
        if self._sock is not None:
            self._in.close()
            self._sock.close()

    # -- frames ---------------------------------------------------------------
    def _write(self, op: int, data: bytes) -> None:
        n, mask = len(data), os.urandom(4)
        head = bytes([0x80 | op]) + (bytes([0x80 | n]) if n < 126 else b"\xfe" + struct.pack(">H", n) if n < 65536
                                     else b"\xff" + struct.pack(">Q", n))
        key = (mask * (n // 4 + 1))[:n]
        body = (int.from_bytes(data, "big") ^ int.from_bytes(key, "big")).to_bytes(n, "big")
        self._sock.sendall(head + mask + body)

    def _read(self, n: int) -> bytes:
        data = self._in.read(n)
        if len(data) < n:
            raise ConnectionResetError
        return data

    def _message(self) -> dict:
        whole, kind = b"", 0
        while True:
            try:
                first, n = self._read(2)
                if n >= 126:
                    n = int.from_bytes(self._read(2 if n == 126 else 8), "big")
                data = self._read(n)
            except TimeoutError:
                raise
            except OSError:
                return self._ended(1006, "")
            op = first & 15
            if op == 8:
                code = int.from_bytes(data[:2], "big") if data else 1005
                if not self._closing:
                    self._closing = True
                    try:
                        self._write(8, data[:2])
                    except OSError:
                        pass
                return self._ended(code, data[2:].decode())
            if op == 9:
                self._write(10, data)
            elif op != 10:
                kind = op or kind
                whole += data
                if first & 0x80:
                    return {"type": "websocket.send", **({"text": whole.decode()} if kind == 1 else {"bytes": whole})}

    def _ended(self, code: int, reason: str) -> dict:
        self._end = (code, reason)
        return {"type": "websocket.close", "code": code, "reason": reason}

    # -- as in Starlette ------------------------------------------------------
    def send(self, message: dict) -> None:
        if message.get("type") == "websocket.disconnect":
            self.close(message.get("code", 1000), message.get("reason"))
        elif message.get("text") is not None:
            self.send_text(message["text"])
        else:
            self.send_bytes(message["bytes"])

    def send_text(self, data: str) -> None:
        self._write(1, data.encode())

    def send_bytes(self, data: bytes) -> None:
        self._write(2, bytes(data))

    def send_json(self, data: Any, mode: str = "text") -> None:
        text = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()
        self._write(1 if mode == "text" else 2, text)

    def close(self, code: int = 1000, reason: str | None = None) -> None:
        if not self._closing:
            self._closing = True
            self._write(8, struct.pack(">H", code) + (reason or "").encode())

    def receive(self) -> dict:
        if self._end is not None:
            return self._ended(*self._end)
        try:
            return self._message()
        except TimeoutError:
            raise TimeoutError(f"{self._request.url.path}: no WebSocket message within {self._timeout} s "
                               f"(TestClient(app, timeout=...) changes this)") from None

    def _receive(self) -> dict:
        m = self.receive()
        if m["type"] == "websocket.close":
            raise WebSocketDisconnect(m["code"], m["reason"])
        return m

    def receive_text(self) -> str:
        return self._receive()["text"]

    def receive_bytes(self) -> bytes:
        return self._receive()["bytes"]

    def receive_json(self, mode: str = "text") -> Any:
        m = self._receive()
        return json.loads(m["text"] if mode == "text" else m["bytes"])


class _Transport(httpx.BaseTransport):
    """Sends http://testserver/... to the app's local port; the Host header stays as written."""

    def __init__(self, client: TestClient):
        self._client = client
        self._http = httpx.HTTPTransport(limits=_LIMITS)
        self._used = 0

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        port = self._client._port()
        if port != self._used:  # restarted: the old connections are dead
            self._http.close()
            self._http, self._used = httpx.HTTPTransport(limits=_LIMITS), port
        # a new request: the client files cookies under the host of the original
        url = request.url.copy_with(scheme="http", host="127.0.0.1", port=port)
        return self._http.handle_request(httpx.Request(request.method, url, headers=request.headers, stream=request.stream,
                                                       extensions=request.extensions))

    def close(self) -> None:
        self._http.close()
