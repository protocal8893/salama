"""ASGI middleware around salama's routes: `app.add_middleware(SomeASGIMiddleware, option=...)`.

Rust has read, routed and validated the request before any Python runs. So the middleware gets a `scope` made
from that request, its inner app calls the handler, and what it sends becomes the response."""
from __future__ import annotations

import asyncio
import contextvars
import sys
import traceback
import urllib.parse
from typing import Any, Callable

from . import ProxyStream, Response, SalamaError, StreamingResponse, WebSocket, _WS_VIA, _chunk_bytes, _keep, salama_core
from .datastructures import Headers, State

_END = object()


def make_scope(request: Any) -> dict:
    """The ASGI scope of a request (`request.scope`)."""
    url = request.url
    ws = url.scheme in ("ws", "wss")
    scope = {
        "type": "websocket" if ws else "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "scheme": url.scheme,
        "server": (url.hostname, url.port or (443 if url.scheme in ("https", "wss") else 80)),
        "client": tuple(request.client),
        "root_path": request.root_path,
        "path": urllib.parse.unquote(request.path),
        "raw_path": request.path.encode(),
        "query_string": request.query_string.encode(),
        "headers": request._raw_headers(),
        "path_params": request.path_params,
        "state": request.state._state,
        "app": request.app,
    }
    if ws:
        wanted = request.headers.get("sec-websocket-protocol", "")
        scope["subprotocols"] = [p.strip() for p in wanted.split(",") if p.strip()]
    else:
        scope["method"] = request.method
    return scope


_nobody: Any = None  # the app of a Request(scope) whose scope has none


def scope_parts(scope: dict) -> tuple:
    """What Request(scope) needs: only `type` and `headers` have to be in the scope."""
    global _nobody
    from . import Salama
    if scope["type"] not in ("http", "websocket"):
        raise ValueError(f"Request(scope): the type of the scope is {scope['type']!r}, not 'http'")
    app = scope.get("app")
    if not isinstance(app, Salama):
        if _nobody is None:
            _nobody = Salama(docs_url=None)
        app = _nobody
    path = scope.get("raw_path") or urllib.parse.quote(scope.get("path", ""), safe="/~!$&'()*+,;=:@").encode()
    headers = [(bytes(k).decode("latin-1").lower(), bytes(v).decode("latin-1")) for k, v in scope.get("headers", ())]
    return (app, app, scope.get("method", "GET"), bytes(path).decode("latin-1"), scope.get("query_string", b"").decode("latin-1"),
            headers, [(k, str(v)) for k, v in scope.get("path_params", {}).items()], scope.get("root_path", ""))


def scope_state(scope: dict) -> State:
    state = State()
    object.__setattr__(state, "_state", scope.setdefault("state", {}))
    return state


def server_of(scope: dict) -> str | None:
    """`host:port` of the scope, for a request without a Host header."""
    host, port = scope.get("server") or (None, None)
    if host is None:
        return None
    if ":" in host:
        host = f"[{host}]"
    default = 443 if scope.get("scheme", "http") in ("https", "wss") else 80
    return host if port in (None, default) else f"{host}:{port}"


async def respond(out: Any, send: Callable) -> None:
    """`await response(scope, receive, send)`: any response, from code that has only the ASGI functions."""
    if isinstance(out, ProxyStream):
        raise RuntimeError("the answer of app.proxy() can only be sent by salama itself")
    if isinstance(out, StreamingResponse):
        await send({"type": "http.response.start", "status": out.status_code, "headers": _stream_headers(out)})
        await _stream(out, send)
    else:
        status, raw, body = salama_core.response_parts(out)
        await send({"type": "http.response.start", "status": status, "headers": raw})
        await send({"type": "http.response.body", "body": body, "more_body": False})
    if (tasks := getattr(out, "background", None)) is not None:
        await tasks()


def scope_headers(scope: dict) -> Headers:
    d: dict = {}
    for k, v in scope["headers"]:
        k, v = k.decode("latin-1").lower(), v.decode("latin-1")
        d[k] = f"{d[k]}; {v}" if k == "cookie" and k in d else v
    return Headers._lower(d)


def _use_scope(request: Any, scope: dict) -> None:
    """What the middleware changed in the scope is what the handler sees."""
    request._set_scope(scope)
    state = request.state
    if scope.get("state") is not state._state and isinstance(scope.get("state"), dict):
        object.__setattr__(state, "_state", scope["state"])


def _response(status: int, raw: list, body: bytes | None, content: Any = None, background: Any = None) -> Any:
    headers, cookies = Headers(), []
    for k, v in raw:
        k, v = bytes(k).decode("latin-1").lower(), bytes(v).decode("latin-1")
        if k == "set-cookie":
            cookies.append(v)
        elif k in headers:
            headers.append(k, v)
        else:
            headers[k] = v
    if body is None:
        r = StreamingResponse(content, status, None, headers.pop("content-type", "application/octet-stream"))
        r.headers = headers
    else:
        headers.pop("content-length", None)  # Rust sets it
        r = Response(body=body, status_code=status, background=background)
        r.headers = headers
    r._cookies = cookies
    return r


class _Call:
    """One request on its way through one ASGI middleware."""

    def __init__(self, name: str, request: Any, call_next: Callable):
        self.name, self.request, self.call_next = name, request, call_next
        self.path = request.scope["path"]
        self.method = request.method
        self.asked = False
        self.over = asyncio.Event()  # the response is complete, or the client left
        self.result = asyncio.get_running_loop().create_future()
        self.start: dict | None = None
        self.queue: asyncio.Queue | None = None  # when streaming
        self.held: list[bytes] = []
        self.background = self.proxy = None

    async def receive(self) -> dict:
        if not self.asked:
            self.asked = True
            return {"type": "http.request", "body": bytes(self.request.body), "more_body": False}
        await self.over.wait()
        return {"type": "http.disconnect"}

    async def send(self, message: dict) -> None:
        kind = message["type"]
        if kind == "http.response.start":
            if self.start is not None:
                raise RuntimeError(f"{self.name} sent http.response.start twice")
            self.start = message
            return
        if kind != "http.response.body":
            raise RuntimeError(f"{self.name} sent {kind!r}, which salama does not support")
        if self.start is None:
            raise RuntimeError(f"{self.name} sent a body before http.response.start")
        if self.over.is_set():
            return
        body, more = bytes(message.get("body", b"")), message.get("more_body", False)
        if self.queue is not None:
            if body:
                await self.queue.put(body)
            if not more:
                await self.queue.put(_END)
                self.over.set()
            return
        if (proxy := message.get("salama.response")) is not None:
            kept = _response(200, self.start.get("headers", ()), b"")
            proxy.headers, proxy._cookies = dict(kept.headers), kept._cookies
            self._finish(proxy)
            return
        self.held.append(body)
        status, headers = self.start["status"], list(self.start.get("headers", ()))
        size = next((int(v) for k, v in headers if bytes(k).lower() == b"content-length"), None)
        if not more or (size is not None and sum(map(len, self.held)) >= size > 0):
            body = b"".join(self.held)
            if self.proxy is not None and not body and status == 200:
                raise RuntimeError(f"{self.name} rebuilds the response body, which it cannot do for a ProxyStream: Rust relays it")
            self._finish(_response(status, headers, body, background=self.background))
            return
        self.queue = asyncio.Queue(4)  # then the middleware waits for the client
        if body:
            self.queue.put_nowait(body)
        self._set(_response(status, headers, None, self._chunks()))

    def _set(self, response: Any) -> None:
        if not self.result.done():
            self.result.set_result(response)

    def _finish(self, response: Any) -> None:
        self._set(response)
        self.over.set()

    async def _chunks(self) -> Any:
        ended = False
        try:
            while True:
                item = await self.queue.get()
                if item is _END:
                    ended = True
                    return
                if isinstance(item, BaseException):
                    ended = True
                    raise item
                yield item
        finally:
            self.over.set()
            if not ended:  # the client left
                self.task.cancel()

    def _ended(self, task: asyncio.Task) -> None:
        error = asyncio.CancelledError() if task.cancelled() else task.exception()
        if not self.result.done():
            self.result.set_exception(error or RuntimeError(f"{self.name} ended without sending a response"))
        elif self.queue is not None and not self.over.is_set():  # the stream is cut: the client sees it is incomplete
            _keep(asyncio.get_running_loop().create_task(self.queue.put(error or RuntimeError(f"{self.name} did not finish the response"))))
        elif error is not None and not task.cancelled():
            traceback.print_exception(error)  # the response has been sent
        self.over.set()

    async def app(self, scope: dict, receive: Callable, send: Callable) -> None:
        """What the middleware calls: the next middleware, or the handler."""
        request = self.request
        if scope["path"] != self.path or scope["method"] != self.method:
            raise RuntimeError(f"{self.name} changed the path or method of the request; salama has already chosen the route. "
                               f"Answer with a redirect instead")
        _use_scope(request, scope)
        if receive != self.receive:  # it wants to see the body, or to change it
            got = []
            while (m := await receive())["type"] == "http.request":
                got.append(m.get("body", b""))
                if not m.get("more_body", False):
                    break
            if b"".join(got) != request.body:
                raise RuntimeError(f"{self.name} changed the request body; salama has already read and validated it")
        out = await self.call_next(request)
        if isinstance(out, ProxyStream):
            self.proxy = out
            raw = [(k.lower().encode("latin-1"), str(v).encode("latin-1")) for k, v in out.headers.items()]
            await send({"type": "http.response.start", "status": 200, "headers": raw + _cookies(out)})
            await send({"type": "http.response.body", "body": b"", "more_body": False, "salama.response": out})
        elif isinstance(out, StreamingResponse):
            await send({"type": "http.response.start", "status": out.status_code, "headers": _stream_headers(out)})
            await _stream(out, send)
        else:
            self.background = out.background
            status, raw, body = salama_core.response_parts(out)
            await send({"type": "http.response.start", "status": status, "headers": raw})
            await send({"type": "http.response.body", "body": body, "more_body": False})


def _stream_headers(out: Any) -> list:
    raw = [(k.encode("latin-1"), str(v).encode("latin-1")) for k, v in out.headers.items()]
    if "content-type" not in out.headers and out.media_type:
        raw.append((b"content-type", salama_core.with_charset(out.media_type).encode("latin-1")))
    return raw + _cookies(out)


def _cookies(out: Any) -> list:
    return [(b"set-cookie", c.encode("latin-1")) for c in out._cookies]


async def _stream(out: StreamingResponse, send: Callable) -> None:
    content = out.content
    chunks = content if hasattr(content, "__aiter__") else _threaded(iter(content))
    limit = asyncio.timeout(out.timeout)
    try:
        async with limit:
            async for chunk in chunks:
                if b := _chunk_bytes(chunk):
                    await send({"type": "http.response.body", "body": b, "more_body": True})
    except TimeoutError:
        if not limit.expired():
            raise
    finally:
        if (close := getattr(chunks, "aclose", None)) is not None:
            await close()
    await send({"type": "http.response.body", "body": b"", "more_body": False})


async def _threaded(it: Any) -> Any:
    try:
        while (chunk := await asyncio.to_thread(next, it, _END)) is not _END:
            yield chunk
    finally:
        if (close := getattr(it, "close", None)) is not None:
            try:
                close()
            except ValueError:  # still running in its thread
                pass


class _WsCall:
    """One WebSocket on its way through one ASGI middleware."""

    def __init__(self, name: str, request: Any, call_next: Callable):
        self.name, self.request, self.call_next = name, request, call_next
        self.path = request.scope["path"]

    async def app(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["path"] != self.path:
            raise RuntimeError(f"{self.name} changed the path of the WebSocket; salama has already chosen the route")
        _use_scope(self.request, scope)
        await self.call_next(receive, send)


class ViaWebSocket(WebSocket):
    """The handler's WebSocket when ASGI middleware is around it: what it receives and sends passes through that."""

    def __init__(self, request: Any, receive: Callable, send: Callable):
        super().__init__(request)
        self._receive, self._out = receive, send
        self._connected = False

    async def _connect(self) -> None:
        if not self._connected:
            self._connected = True
            await self._receive()  # websocket.connect

    async def accept(self, subprotocol: str | None = None) -> None:
        await self._connect()
        await self._out({"type": "websocket.accept", "subprotocol": subprotocol, "headers": []})

    async def close(self, code: int = 1000, reason: str = "") -> None:
        await self._connect()
        await self._out({"type": "websocket.close", "code": code, "reason": reason})

    async def _recv(self) -> tuple:
        await self._connect()
        m = await self._receive()
        if m["type"] == "websocket.disconnect":
            return "close", (m.get("code", 1005), m.get("reason") or "")
        return ("text", m["text"]) if m.get("text") is not None else ("bytes", m["bytes"])

    async def _send(self, data: Any, text: bool) -> None:
        await self._out({"type": "websocket.send", "text" if text else "bytes": data})


_warned: set = set()


def _ws_ends(request: Any) -> tuple[Callable, Callable]:
    """receive and send of the real connection, for the outermost middleware."""
    ws = WebSocket(request)
    connected = False

    async def receive() -> dict:
        nonlocal connected
        if not connected:
            connected = True
            return {"type": "websocket.connect"}
        return await ws.receive()

    async def send(m: dict) -> None:
        kind = m["type"]
        if kind == "websocket.accept":
            if m.get("headers") and "accept" not in _warned:
                _warned.add("accept")
                print("salama: warning: headers in websocket.accept are not sent", file=sys.stderr)
            await ws.accept(m.get("subprotocol"))
        elif kind == "websocket.send":
            text = m.get("text") is not None
            await WebSocket._send(ws, m["text"] if text else bytes(m["bytes"]), text)
        elif kind in ("websocket.close", "websocket.http.response.start"):  # before accept: the client gets a 403
            await ws.close(m.get("code", 1000), m.get("reason") or "")
        elif kind != "websocket.http.response.body":
            raise RuntimeError(f"unknown ASGI message {kind!r}")

    return receive, send


async def run_websocket(middleware: list, request: Any, handler: Callable) -> None:
    async def innermost(receive: Callable, send: Callable) -> None:
        token = _WS_VIA.set((receive, send))
        try:
            await handler()
        finally:
            _WS_VIA.reset(token)

    call = innermost
    for m in middleware:
        call = (lambda m, n: (lambda receive, send: m._salama_ws(request, n, receive, send)))(m, call)
    await call(*_ws_ends(request))


def adapt(factory: Callable, args: tuple, options: dict) -> Callable:
    """An ASGI middleware as `async def f(request, call_next)`, for salama's own chain; `f._salama_ws` for WebSockets."""
    name = getattr(factory, "__name__", None) or repr(factory)
    current: contextvars.ContextVar = contextvars.ContextVar(f"salama {name}")

    async def inner(scope: dict, receive: Callable, send: Callable) -> None:
        call = current.get(None)
        if call is None:
            raise RuntimeError(f"{name} called its app outside of a request")
        await call.app(scope, receive, send)

    instance = factory(inner, *args, **options)
    if not callable(instance):
        raise SalamaError(f"add_middleware({name}): it must be an ASGI middleware (a class with "
                          f"`async def __call__(self, scope, receive, send)`) or a subclass of BaseHTTPMiddleware from "
                          f"salama.middleware.base; a function goes in @app.middleware(\"http\")")

    async def middleware(request: Any, call_next: Callable) -> Any:
        call = _Call(name, request, call_next)

        async def run() -> None:
            current.set(call)
            await instance(request.scope, call.receive, call.send)

        # a task: the middleware may go on after the response has started (a stream) or ended (its own cleanup)
        call.task = task = asyncio.get_running_loop().create_task(run())
        _keep(task)
        task.add_done_callback(call._ended)
        try:
            return await call.result
        except asyncio.CancelledError:
            task.cancel()
            raise

    async def websocket(request: Any, call_next: Callable, receive: Callable, send: Callable) -> None:
        token = current.set(_WsCall(name, request, call_next))
        try:
            await instance(request.scope, receive, send)
        finally:
            current.reset(token)

    middleware.__name__ = name
    middleware._salama_ws = websocket
    return middleware
