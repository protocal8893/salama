"""Test an app without starting a server yourself, as with `fastapi.testclient` (needs httpx):

    from salama.testclient import TestClient
    from main import app

    client = TestClient(app)

    def test_hello():
        assert client.get("/").json() == {"message": "Hello!"}

The app runs in this process, behind the real Rust server on a free local port, so tests see
exactly what users get. It starts at the first request; `with TestClient(app) as client:` also
runs the shutdown code at the end of the block. Changing `app.dependency_overrides` restarts it."""
from __future__ import annotations

import atexit
import socket
import threading

try:
    import httpx
except ImportError:
    raise ImportError("salama.testclient needs httpx: pip install httpx") from None

from . import _listen, salama_core

__all__ = ["TestClient"]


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
        self._overrides: dict = {}
        super().__init__(headers={"user-agent": "testclient", **(headers or {})}, cookies=cookies,
                         base_url=base_url, follow_redirects=follow_redirects, timeout=timeout,
                         transport=_Transport(self), trust_env=False)
        atexit.register(self._stop)

    def _port(self) -> int:
        if self._server is not None and self._overrides != self.app.dependency_overrides:
            self._stop()
        if self._server is None:
            self._overrides = dict(self.app.dependency_overrides)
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

    def websocket_connect(self, *_a, **_kw):
        raise NotImplementedError("TestClient cannot open WebSockets yet; run the app and use the `websockets` package")


class _Transport(httpx.BaseTransport):
    """Sends http://testserver/... to the app's local port; the Host header stays as written."""

    def __init__(self, client: TestClient):
        self._client = client
        self._http = httpx.HTTPTransport()
        self._used = 0

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        port = self._client._port()
        if port != self._used:  # restarted: the old connections are dead
            self._http.close()
            self._http, self._used = httpx.HTTPTransport(), port
        # a new request: the client files cookies under the host of the original
        url = request.url.copy_with(scheme="http", host="127.0.0.1", port=port)
        return self._http.handle_request(httpx.Request(request.method, url, headers=request.headers, stream=request.stream,
                                                       extensions=request.extensions))

    def close(self) -> None:
        self._http.close()
