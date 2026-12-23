"""Salama (prototype): FastAPI-style Python API on top of a Rust core.

Handlers are plain Python functions with type hints, like FastAPI. At startup
Salama turns each signature into a "request plan" (which values the handler needs,
where they come from, and their types) and hands the plan to the Rust core.
Rust then does HTTP, routing, parsing, validation and JSON encoding; Python only
runs the handler body.

Handlers may be `def` (run directly on a Rust thread) or `async def` (run on
one of N asyncio event loops, one per loop thread). `Depends(...)` works like in
FastAPI, including `yield` dependencies: dependency parameters are merged into
the route's request plan, so Rust validates them too.

Also: `Request` / `Response` objects, native CORS (`app.add_cors`, handled in
Rust, never reaches Python), FastAPI-style `@app.middleware("http")` (runs in
Python: the slow path), and `app.run(workers=N)` for several processes sharing
one listening socket (useful on Python builds with the GIL).

Prototype limits: HTTP/1.1 only.
"""

from __future__ import annotations

import asyncio
import collections
import dataclasses
import datetime
import enum
import functools
import http
import inspect
import multiprocessing
import os
import pickle
import random
import socket
import sys
import threading
import time
import re
import traceback
import json as _json
import types
import typing
from pathlib import Path as _FsPath
from typing import Any, Callable

from . import salama_core
from .salama_core import Request
from .images import image_url, img_tag

try:
    from importlib.metadata import version as _version

    __version__ = _version("salama")
except Exception:  # running from a source checkout
    __version__ = "0.0.0"

__all__ = ["img_tag", "image_url", "Salama", "ResponseCache", "Postgres", "Transaction", "Loader", "PgError", "DatabaseUnavailable", "RawJSON", "Query", "Header", "Depends", "Request", "Response", "JSONResponse", "PlainTextResponse",
           "StreamingResponse", "EventSourceResponse", "ProxyStream", "format_sse",
           "WebSocket", "WebSocketDisconnect", "publish", "topics", "websocket_stats",
           "HTMLResponse", "SalamaError", "HTTPException", "APIRouter", "Path"]

_REQ = "__salama_request__"  # hidden plan parameter used by middleware


class Response:
    """Return this from a handler (or middleware) to control status and headers.

    `content` is JSON-encoded in Rust (a `str` is sent as text); `body` is sent as is.
    """

    __salama_response__ = True

    def __init__(self, content: Any = None, status_code: int = 200, headers: dict | None = None,
                 media_type: str | None = None, body: bytes | str | None = None):
        self.content = content
        self.status_code = status_code
        self.headers = dict(headers or {})
        self.media_type = media_type
        self.body = body

    def __repr__(self) -> str:
        return f"<Response {self.status_code}>"


class JSONResponse(Response):
    pass


class PlainTextResponse(Response):
    def __init__(self, content: str = "", **kw):
        super().__init__(body=content, media_type="text/plain; charset=utf-8", **kw)


class HTMLResponse(Response):
    def __init__(self, content: str = "", **kw):
        super().__init__(body=content, media_type="text/html; charset=utf-8", **kw)


# ------------------------------------------------------------------ streamed responses

_LOOPS: list = []  # the app's event loops (async generators returned by `def` handlers run there)


def _chunk_bytes(chunk) -> bytes:
    if isinstance(chunk, bytes):
        return chunk
    if isinstance(chunk, str):
        return chunk.encode()
    if isinstance(chunk, (bytearray, memoryview)):
        return bytes(chunk)
    raise TypeError(f"a StreamingResponse generator yields str or bytes, not {type(chunk).__name__}")


class _Resume:
    """Awaits the rest of an awaitable that already ran up to its first wait (`first`)."""

    __slots__ = ("aw", "first")

    def __init__(self, aw, first):
        self.aw, self.first = aw, first

    def __await__(self):
        aw, v = self.aw, self.first
        while True:
            try:
                res = yield v
            except GeneratorExit:
                aw.close()
                raise
            except BaseException as e:
                try:
                    v = aw.throw(e)
                except StopIteration as s:
                    return s.value
            else:
                try:
                    v = aw.send(res)
                except StopIteration as s:
                    return s.value


def _set_result(fut, value) -> None:
    if not fut.done():
        fut.set_result(value)


class StreamingResponse:
    """Sends what a generator yields as it yields it (str or bytes chunks).

        @app.get("/count")
        async def count():
            async def numbers():
                for i in range(10):
                    yield f"{i}\n"
                    await asyncio.sleep(1)
            return StreamingResponse(numbers())

    - async generators run on the event loop; sync generators on a thread of their own
    - backpressure: at most `buffer` chunks wait for a slow client; then the generator waits
    - the client goes away: an async generator is cancelled at once (`CancelledError` where it
      waits, then its `finally` runs: close what it opened there); a sync one stops at its next yield
    - `timeout`: seconds for the whole stream, then it ends
    - the generator raises: what it sent stays sent, then the connection is cut (the client
      sees an incomplete response, not a complete one)
    - never compressed, never cached
    """

    __salama_stream__ = True

    def __init__(self, content, status_code: int = 200, headers: dict | None = None,
                 media_type: str = "text/plain; charset=utf-8", *, buffer: int = 16, timeout: float | None = None):
        self.content = content
        self.status_code = status_code
        self.headers = dict(headers or {})
        self.media_type = media_type
        self.buffer = buffer
        self.timeout = timeout

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.status_code}>"

    # called from Rust with the writing end of the response body
    def _salama_start(self, sink) -> None:
        c = self.content
        if hasattr(c, "__aiter__"):
            try:
                loop = asyncio.get_running_loop()
                _keep(loop.create_task(self._pump_async(c, sink)))
            except RuntimeError:  # a `def` handler (Rust thread): use one of the app's loops
                if not _LOOPS:
                    sink.close()
                    raise RuntimeError("an async generator needs the app's event loop: return it from an async def handler")
                loop = _LOOPS[hash(id(c)) % len(_LOOPS)]
                loop.call_soon_threadsafe(lambda: _keep(loop.create_task(self._pump_async(c, sink))))
        else:
            threading.Thread(target=self._pump_sync, args=(iter(c), sink), name="salama-stream", daemon=True).start()

    async def _pump_async(self, agen, sink) -> None:
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        sink.on_close(loop, task.cancel)  # the client is gone: stop the generator where it waits
        batch: list[bytes] = []
        size = 0

        async def flush() -> bool:
            nonlocal size
            b = batch[0] if len(batch) == 1 else b"".join(batch)
            batch.clear()
            size = 0
            r = sink.try_send(b)
            if r == 1:  # the client is slow: wait for room
                fut = loop.create_future()
                sink.send_wait(b, loop, fut, _set_result)
                return await fut
            return r == 0

        try:
            async with asyncio.timeout(self.timeout):
                anext_ = agen.__anext__
                while True:
                    # Chunks the generator makes without waiting (e.g. many tokens from one network
                    # read) are joined and sent as one write when it waits: fewer wake-ups, same timing.
                    aw = anext_()
                    try:
                        first = aw.send(None)
                    except StopIteration as e:
                        b = _chunk_bytes(e.value)
                        if b:
                            batch.append(b)
                            size += len(b)
                            if size >= 65536 and not await flush():
                                break
                        continue
                    except StopAsyncIteration:
                        break
                    if batch and not await flush():
                        aw.close()
                        break
                    try:
                        b = _chunk_bytes(await _Resume(aw, first))
                    except StopAsyncIteration:  # ended after waiting
                        break
                    if b:
                        batch.append(b)
                        size += len(b)
                if batch:
                    await flush()
        except (asyncio.CancelledError, TimeoutError):
            pass
        except Exception:  # the head is already sent: log it and cut the stream (not a clean end)
            traceback.print_exc()
            sink.abort()
        finally:
            sink.close()
            aclose = getattr(agen, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except BaseException:
                    pass

    def _pump_sync(self, it, sink) -> None:
        deadline = time.monotonic() + self.timeout if self.timeout else None
        try:
            for chunk in it:
                b = _chunk_bytes(chunk)
                if b and not sink.blocking_send(b):
                    break
                if deadline is not None and time.monotonic() > deadline:
                    break
        except Exception:
            traceback.print_exc()
            sink.abort()
        finally:
            sink.close()
            close = getattr(it, "close", None)
            if close is not None:
                try:
                    close()
                except Exception:
                    pass


def format_sse(item) -> str:
    """One Server-Sent Event. `item`: a str (the data), or a dict with any of data (str, or
    anything JSON), event, id, retry (ms), comment."""
    if isinstance(item, (str, bytes)):
        item = {"data": item.decode() if isinstance(item, bytes) else item}
    out = []
    if item.get("comment") is not None:
        out += [f": {line}" for line in str(item["comment"]).splitlines() or [""]]
    for key in ("event", "id"):
        if item.get(key) is not None:
            v = str(item[key])
            if "\n" in v or "\r" in v:
                raise ValueError(f"SSE {key} cannot contain a line break")
            out.append(f"{key}: {v}")
    if item.get("retry") is not None:
        out.append(f"retry: {int(item['retry'])}")
    if "data" in item:
        d = item["data"]
        if not isinstance(d, str):
            d = _json.dumps(d, separators=(",", ":"), ensure_ascii=False)
        out += [f"data: {line}" for line in d.split("\n")]
    return "\n".join(out) + "\n\n"


class EventSourceResponse(StreamingResponse):
    """Server-Sent Events (`text/event-stream`) from a generator of events (see format_sse).

        return EventSourceResponse(events(), ping=15)

    `ping`: seconds of silence after which a comment line is sent, so proxies and browsers keep
    the connection open (async generators only). `retry`: ms the browser waits before reconnecting.
    """

    def __init__(self, content, status_code: int = 200, headers: dict | None = None, *, ping: float | None = 15,
                 retry: int | None = None, buffer: int = 16, timeout: float | None = None):
        h = {"cache-control": "no-cache", "x-accel-buffering": "no", **(headers or {})}
        gen = self._async_events(content, ping, retry) if hasattr(content, "__aiter__") else self._sync_events(content, retry)
        super().__init__(gen, status_code, h, "text/event-stream; charset=utf-8", buffer=buffer, timeout=timeout)

    @staticmethod
    def _sync_events(content, retry):
        if retry is not None:
            yield f"retry: {int(retry)}\n\n"
        it = iter(content)
        try:
            for item in it:
                yield format_sse(item)
        finally:
            close = getattr(it, "close", None)
            if close is not None:
                close()

    @staticmethod
    async def _async_events(content, ping, retry):
        if retry is not None:
            yield f"retry: {int(retry)}\n\n"
        it = content.__aiter__()
        nxt = None
        try:
            while True:
                if nxt is None:
                    nxt = asyncio.ensure_future(it.__anext__())
                if ping:
                    done, _ = await asyncio.wait({nxt}, timeout=ping)
                    if not done:
                        yield ": ping\n\n"
                        continue
                try:
                    item = await nxt
                except StopAsyncIteration:
                    return
                nxt = None
                yield format_sse(item)
        finally:
            if nxt is not None and not nxt.done():
                nxt.cancel()
            aclose = getattr(it, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except BaseException:
                    pass


class ProxyStream:
    """Relays an upstream HTTP response to the client from Rust, chunk by chunk as it arrives:
    no Python per chunk (for LLM token streams, server-sent events, big downloads).

        return ProxyStream("http://llm:8080/v1/chat/completions", json=payload,
                           fallback=["http://llm-2:8080/v1/chat/completions"],
                           on_done=log_usage)

    - `fallback`: tried in turn when an upstream cannot be reached, answers 5xx, or sends no
      response head within `first_byte_timeout` (nothing has reached the client yet then)
    - an upstream given as (url, {header: value}) gets its own headers (e.g. its API key)
    - the client goes away: the upstream connection is closed at once (it stops generating)
    - `idle_timeout`: seconds without data from the upstream, then the stream ends; `timeout`: in all
    - `done_marker` (e.g. b"data: [DONE]"): once relayed, a client hanging up counts as completed
    - an upstream that fails mid-stream (stalls, errors, closes early): `error_tail` is sent last
      (e.g. an SSE error event); without one the connection is cut so the client sees it
    - `on_done(stats, captured)`: called once at the end, on a Rust thread (keep it short and
      thread-safe): stats has outcome (completed / client_gone / upstream_stalled /
      upstream_error / upstream_failed / timeout), upstream (index), attempts, status, bytes,
      events (blank-line separated SSE events), matches (times `count` appeared in the body,
      e.g. count='"content"' counts LLM tokens), first_byte_ms, total_ms; captured is the first
      `capture` bytes of the body (None when capture=0)
    - plain http:// upstreams (a private network, a local model server, a TLS-terminating
      sidecar); for an https API call it from Python and return a StreamingResponse
    """

    __salama_proxy__ = True

    def __init__(self, url, *, method: str = "POST", headers: dict | None = None, body: bytes | str | None = None,
                 json: Any = None, fallback=(), response_headers: dict | None = None, first_byte_timeout: float = 30.0,
                 idle_timeout: float = 60.0, timeout: float | None = None, capture: int = 0, buffer: int = 16,
                 count: bytes | str = b"", done_marker: bytes | str = b"", error_tail: bytes | str = b"",
                 on_done=None):
        common = dict(headers or {})
        if json is not None:
            body = _json.dumps(json, separators=(",", ":"), ensure_ascii=False)
            common.setdefault("content-type", "application/json")
        self.body = body.encode() if isinstance(body, str) else (body or b"")
        self.upstreams = []
        for u in [url, *fallback]:
            u_url, u_headers = (u, {}) if isinstance(u, str) else u
            self.upstreams.append((u_url, list({**common, **u_headers}.items())))
        self.method = method
        self.headers = dict(response_headers or {})
        self.first_byte_timeout = float(first_byte_timeout)
        self.idle_timeout = float(idle_timeout)
        self.timeout = None if timeout is None else float(timeout)
        self.capture = int(capture)
        self.count = count.encode() if isinstance(count, str) else bytes(count)
        self.error_tail = error_tail.encode() if isinstance(error_tail, str) else bytes(error_tail)
        self.done_marker = done_marker.encode() if isinstance(done_marker, str) else bytes(done_marker)
        self.buffer = int(buffer)
        self.on_done = on_done


# ------------------------------------------------------------------ WebSockets

class WebSocketDisconnect(Exception):
    """The client closed the connection (or it was lost: code 1006)."""

    def __init__(self, code: int = 1000, reason: str = ""):
        super().__init__(f"WebSocket closed ({code}{': ' + reason if reason else ''})")
        self.code, self.reason = code, reason


class WebSocket:
    """A WebSocket connection, as given to an `@app.websocket` handler (like FastAPI's).

        @app.websocket("/ws/{room}")
        async def chat(ws: WebSocket, room: str):
            await ws.accept()
            ws.subscribe(room)                      # receive what is published to the room
            async for text in ws.iter_text():       # until the client disconnects
                ws.publish(room, text)              # to everyone else in the room, sent from Rust

    Rust owns the socket: it answers pings, sends its own, applies the route's message size
    limit and idle timeout, and queues outgoing messages (see `@app.websocket` for what
    happens when a client reads too slowly)."""

    def __init__(self, request):
        self._req = request
        self._c = request._ws()
        self.headers = request.headers
        self.query_params = request.query_params
        self.path_params = request.path_params
        self.url_path = request.path

    def __repr__(self) -> str:
        return f"<WebSocket {self.url_path} #{self._c.id()}>"

    @property
    def id(self) -> int:
        """A number unique to this connection (in this process)."""
        return self._c.id()

    async def accept(self, subprotocol: str | None = None) -> None:
        self._c.accept(subprotocol)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        """Close the connection. Before accept(): refuse it (the client gets HTTP 403)."""
        self._c.close(code, reason)

    async def _recv(self):
        c = self._c
        while True:
            m = c.try_recv()
            if m is not None:
                return m
            loop = asyncio.get_running_loop()
            fut = loop.create_future()
            c.wait_recv(loop, fut, _set_result)
            await fut

    async def receive(self) -> dict:
        """{"type": "websocket.receive", "text" or "bytes": ...} or {"type": "websocket.disconnect", "code": ...}"""
        kind, v = await self._recv()
        if kind == "close":
            return {"type": "websocket.disconnect", "code": v[0], "reason": v[1]}
        return {"type": "websocket.receive", kind: v}

    async def receive_text(self) -> str:
        kind, v = await self._recv()
        if kind == "close":
            raise WebSocketDisconnect(*v)
        return v if kind == "text" else v.decode()

    async def receive_bytes(self) -> bytes:
        kind, v = await self._recv()
        if kind == "close":
            raise WebSocketDisconnect(*v)
        return v if kind == "bytes" else v.encode()

    async def receive_json(self) -> Any:
        return _json.loads(await self.receive_text())

    async def iter_text(self):
        """Messages until the client disconnects (then the loop just ends)."""
        try:
            while True:
                yield await self.receive_text()
        except WebSocketDisconnect:
            return

    async def iter_bytes(self):
        try:
            while True:
                yield await self.receive_bytes()
        except WebSocketDisconnect:
            return

    async def iter_json(self):
        try:
            while True:
                yield await self.receive_json()
        except WebSocketDisconnect:
            return

    async def _send(self, data, text: bool) -> None:
        r = self._c.send(data, text)
        if r == 0 or r == 3:  # queued, or dropped by slow="drop"
            return
        if r == 1:  # slow="wait": wait for room in the queue
            loop = asyncio.get_running_loop()
            fut = loop.create_future()
            self._c.send_wait(data, text, loop, fut, _set_result)
            if await fut:
                return
        raise WebSocketDisconnect(1008 if r == 4 else 1006)

    async def send_text(self, data: str) -> None:
        await self._send(data, True)

    async def send_bytes(self, data: bytes) -> None:
        await self._send(bytes(data), False)

    async def send_json(self, data: Any) -> None:
        await self._send(_json.dumps(data, separators=(",", ":"), ensure_ascii=False), True)

    def subscribe(self, topic: str) -> None:
        """Messages published to `topic` (publish()) are sent to this connection, by Rust."""
        self._c.subscribe(str(topic))

    def unsubscribe(self, topic: str) -> None:
        self._c.unsubscribe(str(topic))

    def publish(self, topic: str, data, include_self: bool = False) -> int:
        """Send `data` (str, bytes, or anything JSON) to every subscriber of `topic` except this
        connection (unless include_self). See salama.publish."""
        return publish(topic, data, _skip=None if include_self else self)

    @property
    def dropped(self) -> int:
        """Messages not delivered to this client because it read too slowly."""
        return self._c.dropped()


def _ws_payload(data) -> tuple:
    if isinstance(data, str):
        return data, True
    if isinstance(data, (bytes, bytearray, memoryview)):
        return bytes(data), False
    return _json.dumps(data, separators=(",", ":"), ensure_ascii=False), True


def publish(topic: str, data, _skip: "WebSocket | None" = None) -> int:
    """Send `data` (str, bytes, or anything JSON) to every WebSocket subscribed to `topic`.

    The message is framed once and handed to a Rust task that puts it in each subscriber's send
    queue, without the GIL; publish() returns at once. A subscriber whose queue is full misses it
    (publish never waits for a slow client). Messages to a topic arrive in the order published.
    With workers=N it reaches the other workers' subscribers too (through the master process).
    Returns how many subscribers in this process it is sent to."""
    payload, text = _ws_payload(data)
    if _skip is not None:
        sent = _skip._c.publish(str(topic), payload, text, False)
    else:
        sent = salama_core.ws_publish(str(topic), payload, text)
    _bus_send(("__ws__", str(topic), payload, text))
    return sent


def topics() -> dict:
    """Subscribers per topic in this process."""
    return dict(salama_core.ws_topic_sizes())


def websocket_stats() -> dict:
    """This process's WebSockets: open now, accepted since start, messages dropped for slow
    clients. (Open WebSockets are limited by Salama(max_connections=...), counted apart from
    HTTP connections; over the limit a new one gets HTTP 503.)"""
    open_, accepted, dropped = salama_core.ws_stats()
    return {"open": open_, "accepted": accepted, "dropped": dropped}


class SalamaError(Exception):
    """A mistake in the app found at startup. The message names the function and the fix."""


class HTTPException(Exception):
    """Raise in a handler or dependency to answer with an error, like FastAPI:
    `raise HTTPException(404, "Anime not found")` -> 404 {"detail": "Anime not found"}."""

    def __init__(self, status_code: int, detail: Any = None, headers: dict | None = None):
        if detail is None:
            try:
                detail = http.HTTPStatus(status_code).phrase
            except ValueError:
                detail = "Error"
        super().__init__(status_code, detail)
        self.status_code = status_code
        self.detail = detail
        self.headers = dict(headers or {})

    def _salama_as_response(self) -> "Response":  # called from Rust
        return JSONResponse({"detail": self.detail}, status_code=self.status_code, headers=self.headers)

    def __repr__(self) -> str:
        return f"HTTPException(status_code={self.status_code}, detail={self.detail!r})"


_SUPPORTED_TYPES = ("int, float, str, bool, list[...], dict, Any, X | None, "
                    "or a Pydantic model / dataclass / TypedDict")

_DOCS_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>{title} - docs</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css"></head>
<body><div id="swagger-ui"></div>
<script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
<script>SwaggerUIBundle({{url: "/openapi.json", dom_id: "#swagger-ui"}});</script>
</body></html>"""


def _bind(host: str, port: int) -> socket.socket:
    """Take the port without opening it yet (see _listen), so a port in use is reported at once."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "posix":  # as socket.create_server does; on Windows it would allow two servers on a port
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
    except OSError as e:
        sock.close()
        raise _port_error(host, port, e) from None
    return sock


def _listen(sock: socket.socket, host: str, port: int) -> None:
    """Open the port: called once the startup hooks have finished, so no request waits for them."""
    try:
        sock.listen(4096)
    except OSError as e:  # on Linux two servers can bind the same port; the second one fails here
        raise _port_error(host, port, e) from None


def _port_error(host: str, port: int, e: OSError) -> SalamaError:
    in_use = getattr(e, "winerror", None) in (10048, 10013) or e.errno in (98, 48, 10048)
    if in_use:
        return SalamaError(f"port {port} is in use (another server is running on it); "
                           f"try --port {port + 1}, or stop the other server")
    return SalamaError(f"cannot listen on {host}:{port}: {e.strerror or e}")


def _find_app(module: str, name: str) -> "Salama":
    import importlib

    mod = sys.modules.get(module) if module == "__main__" else importlib.import_module(module)
    return getattr(mod, name)


# With workers=N: this worker's end of a pipe to the master, which passes every cache
# invalidation on to the other workers (see Salama.run and ResponseCache). None in one process.
_BUS = None
_BUS_LOCK = threading.Lock()


def _bus_send(msg: tuple) -> None:
    if _BUS is None:
        return
    try:
        with _BUS_LOCK:
            _BUS.send(msg)
    except (OSError, EOFError, ValueError):  # master gone: the worker is about to exit anyway
        pass


def _bus_receive(conn) -> None:
    """Worker thread: apply invalidations made by the other workers."""
    while True:
        try:
            msg = conn.recv()
        except (EOFError, OSError):
            return
        if len(msg) == 4 and msg[0] == "__ws__":  # publish() in another worker
            salama_core.ws_publish(msg[1], msg[2], msg[3])
            continue
        path, prefix = msg
        salama_core.cache_invalidate(path, prefix)


def _bus_relay(conns: list, stop: threading.Event) -> None:
    """Master thread: pass each worker's invalidation on to every other worker."""
    from multiprocessing.connection import wait

    live = list(conns)
    while live and not stop.is_set():
        for c in wait(live, timeout=0.5):
            try:
                msg = c.recv()
            except (EOFError, OSError):
                live.remove(c)
                continue
            for other in live:
                if other is not c:
                    try:
                        other.send(msg)
                    except (OSError, ValueError):
                        pass


def _wait_ready(pipes: list) -> list:
    """Master: wait until every worker has finished its startup hooks or exited; returns the ready ones."""
    from multiprocessing.connection import wait

    waiting, ready = list(pipes), []
    while waiting:
        for c in wait(waiting, timeout=0.2):  # the timeout lets Ctrl+C through on Windows
            waiting.remove(c)
            try:
                c.recv()
                ready.append(c)
            except (EOFError, OSError):  # exited: its startup failed (it printed why)
                pass
    return ready


def _worker_main(app: "Salama", sock: socket.socket | None, host: str, port: int, threads: int, loops: int,
                 ctl, bus=None) -> None:
    """ctl: pipe to the master. Worker -> master: ready. Master -> worker: the port is open; closed = stop.

    On Windows `sock` is None and the "open" message carries the socket: a copy made before
    listen() would never accept there. Elsewhere all copies are one socket."""
    import _thread

    port_open = threading.Event()
    opened: list = []

    global _BUS
    if bus is not None:
        _BUS = bus
        threading.Thread(target=_bus_receive, args=(bus,), daemon=True, name="salama-cache-bus").start()

    def watch_parent() -> None:
        # Exit if the master process dies (e.g. killed), instead of keeping the port.
        # Waits on the parent's sentinel: a process handle on Windows (where
        # TerminateProcess skips the master's cleanup), a pipe on POSIX.
        multiprocessing.parent_process().join()
        os._exit(0)

    def watch_stop() -> None:
        # Graceful stop: the master closes its end of the pipe; interrupt serve() so shutdown
        # hooks run. (A pipe, not an Event: Event.set() can block forever when a waiting
        # process was already killed.)
        try:
            while True:
                opened.append(ctl.recv())
                port_open.set()
        except (EOFError, OSError):
            pass
        if not _STOPPING.is_set():  # Ctrl+C may have reached this worker already
            _thread.interrupt_main()

    threading.Thread(target=watch_parent, daemon=True).start()
    threading.Thread(target=watch_stop, daemon=True).start()

    def on_ready() -> socket.socket:
        try:
            ctl.send("ready")
        except OSError:  # the master is stopping: watch_stop interrupts the wait below
            pass
        while not port_open.wait(0.1):  # short waits: a longer one ignores interrupts on Windows
            pass
        return sock or socket.fromshare(opened[0])

    try:
        app._serve(host, port, threads, loops, on_ready)
    except KeyboardInterrupt:
        pass

_SCALARS = {int: "int", float: "float", str: "str", bool: "bool"}
_LIFESPANS: dict = {}  # event loop -> entered lifespan context
_PATH_PARAM = re.compile(r"{([A-Za-z_][A-Za-z0-9_]*)}")


_CONSTRAINTS = ("ge", "gt", "le", "lt", "min_length", "max_length")


class _Marker:
    source = ""

    def __init__(self, default: Any = inspect.Parameter.empty, *, ge: float | None = None, gt: float | None = None,
                 le: float | None = None, lt: float | None = None, min_length: int | None = None,
                 max_length: int | None = None, description: str | None = None):
        # Query(...) / Path(...) mean "required", as in FastAPI
        self.default = inspect.Parameter.empty if default is ... else default
        self.ge, self.gt, self.le, self.lt = ge, gt, le, lt
        self.min_length, self.max_length = min_length, max_length
        self.description = description


class Path(_Marker):
    source = "path"


class Query(_Marker):
    source = "query"


class Header(_Marker):
    source = "header"


class Depends:
    def __init__(self, dependency: Callable):
        self.dependency = dependency


# asyncio keeps only weak references to tasks: a handler waiting on something only it refers to
# would be destroyed by the garbage collector ("Task was destroyed but it is pending!"), and
# its client would get a 500. Every task salama starts is kept here until it is done.
_RUNNING: set = set()


def _keep(task):
    if not task.done():
        _RUNNING.add(task)
        task.add_done_callback(_RUNNING.discard)
    return task


class _Inbox:
    """Hands coroutines from Rust threads to one event loop.

    Waking a loop from another thread costs a system call (a write to its self-pipe), so the
    loop is woken only when its inbox goes from empty to non-empty: under load one wake-up
    starts many requests."""

    __slots__ = ("loop", "items", "scheduled")

    def __init__(self, loop: asyncio.AbstractEventLoop):
        self.loop = loop
        self.items: collections.deque = collections.deque()
        self.scheduled = False

    def drain(self) -> None:
        self.scheduled = False  # before taking items: a later put() schedules another drain
        items = self.items
        create = self.loop.create_task
        add = _RUNNING.add
        while items:
            coro, responder = items.popleft()
            task = create(coro)
            if not task.done():  # finished eagerly: nothing to keep
                add(task)
                task.add_done_callback(_RUNNING.discard)
            task.add_done_callback(responder)


_INBOXES: dict = {}
_STOPPING = threading.Event()  # set once shutdown starts: a second Ctrl+C must not cut the hooks short


def _submit(loop: asyncio.AbstractEventLoop, coro, responder) -> None:
    """Called from Rust: run `coro` on `loop`, then call `responder(task)`."""
    inbox = _INBOXES.get(loop)
    if inbox is None:  # SALAMA_BATCH=0: one wake-up per request
        loop.call_soon_threadsafe(lambda: _keep(loop.create_task(coro)).add_done_callback(responder))
        return
    inbox.items.append((coro, responder))
    if not inbox.scheduled:
        inbox.scheduled = True
        try:
            loop.call_soon_threadsafe(inbox.drain)
        except RuntimeError:  # loop closed (shutdown): later requests must not wait on this flag
            inbox.scheduled = False
            raise


def _finish_dep(gen, exc: BaseException | None) -> BaseException | None:
    """Run a sync `yield` dependency's code after its yield (like FastAPI: the handler's
    exception is thrown into it, so `except`/`finally` blocks see it). Returns a new error, if any."""
    try:
        if exc is None:
            next(gen)
        else:
            gen.throw(exc)
    except StopIteration:
        return None
    except BaseException as e:  # noqa: BLE001
        return None if e is exc else e
    return RuntimeError(f"dependency {gen.__qualname__}() yielded more than once")


def _finish_deps(cleanup: list, exc: BaseException | None) -> None:
    error = None
    for gen in reversed(cleanup):  # every cleanup runs, even when one fails
        error = _finish_dep(gen, exc) or error
    if error is not None:
        raise error


async def _afinish_deps(cleanup: list, exc: BaseException | None) -> None:
    error = None
    for gen in reversed(cleanup):
        if not inspect.isasyncgen(gen):
            error = _finish_dep(gen, exc) or error
            continue
        try:
            if exc is None:
                await gen.__anext__()
            else:
                await gen.athrow(exc)
            error = error or RuntimeError(f"dependency {gen.__qualname__}() yielded more than once")
        except StopAsyncIteration:
            pass
        except BaseException as e:  # noqa: BLE001
            if e is not exc:
                error = error or e
    if error is not None:
        raise error


class _Dep:
    """A resolved dependency: function, its own sub-dependencies and plan params."""

    def __init__(self, fn: Callable, args: list[str], deps: dict[str, "_Dep"]):
        self.fn = fn
        self.args = args  # names of plain (request) params it takes
        self.deps = deps  # param name -> sub-dependency
        self.is_gen = inspect.isgeneratorfunction(fn)
        self.is_agen = inspect.isasyncgenfunction(fn)
        self.is_async = inspect.iscoroutinefunction(fn) or self.is_agen


def _unwrap_optional(tp: Any) -> tuple[Any, bool]:
    """Return (inner type, is_optional) for `X | None` / Optional[X] (Annotated is looked through)."""
    if typing.get_origin(tp) is typing.Annotated:
        tp = typing.get_args(tp)[0]
    origin = typing.get_origin(tp)
    if origin in (typing.Union, types.UnionType):
        args = [a for a in typing.get_args(tp) if a is not type(None)]
        if len(args) == 1 and len(typing.get_args(tp)) == 2:
            return args[0], True
    return tp, False


def _is_model(tp: Any) -> bool:
    return (
        dataclasses.is_dataclass(tp)
        or typing.is_typeddict(tp)
        or hasattr(tp, "model_fields")  # pydantic v2
    )


def _constraints(meta: Any) -> dict:
    """ge/gt/le/lt/min_length/max_length from Field(...), Query(...), annotated_types objects."""
    out: dict = {}
    for m in meta:
        if hasattr(m, "metadata") and isinstance(getattr(m, "metadata"), list):  # pydantic FieldInfo
            out.update(_constraints(m.metadata))
        for name in _CONSTRAINTS:
            v = getattr(m, name, None)
            if v is not None and not callable(v):
                out[name] = v
    return out


def _constrain(kind: Any, cons: dict) -> Any:
    return ("constrained", kind, cons) if cons else kind


def _model_fields(tp: Any) -> list[tuple[str, Any, bool]]:
    if hasattr(tp, "model_fields"):
        # pydantic keeps Field(ge=...) constraints in metadata: re-attach them as Annotated
        return [(n, typing.Annotated[(f.annotation, *f.metadata)] if f.metadata else f.annotation, f.is_required())
                for n, f in tp.model_fields.items()]
    hints = typing.get_type_hints(tp, include_extras=True)
    if typing.is_typeddict(tp):
        req = tp.__required_keys__
        return [(n, t, n in req) for n, t in hints.items()]
    out = []
    for f in dataclasses.fields(tp):
        has_default = f.default is not dataclasses.MISSING or f.default_factory is not dataclasses.MISSING
        out.append((f.name, hints[f.name], not has_default))
    return out


def _kind(tp: Any) -> Any:
    """Translate a Python type hint into the kind spec the Rust core understands."""
    if typing.get_origin(tp) is typing.Annotated:
        base, *meta = typing.get_args(tp)
        return _constrain(_kind(base), _constraints(meta))
    tp, _ = _unwrap_optional(tp)
    if typing.get_origin(tp) is typing.Annotated:
        return _kind(tp)
    if tp in _SCALARS:
        return _SCALARS[tp]
    if tp is datetime.datetime:
        return ("iso", "datetime", datetime.datetime.fromisoformat)
    if tp is datetime.date:
        return ("iso", "date", datetime.date.fromisoformat)
    if isinstance(tp, type) and issubclass(tp, enum.Enum):
        values = [m.value for m in tp]
        if not all(isinstance(v, (str, int)) for v in values):
            raise TypeError(f"unsupported: {tp.__name__} (Enum values must be str or int)")
        return ("choice", values, tp)
    if typing.get_origin(tp) is typing.Literal:
        return ("choice", list(typing.get_args(tp)), None)
    if tp is Any or tp is object:
        return "any"
    origin = typing.get_origin(tp)
    if tp is list or origin is list:
        args = typing.get_args(tp)
        return ("list", _kind(args[0]) if args else "any")
    if tp is dict or origin is dict:
        return "any"
    if _is_model(tp):
        fields = []
        for name, ftp, required in _model_fields(tp):
            _, optional = _unwrap_optional(ftp)
            fields.append((name, _kind(ftp), required and not optional))
        if typing.is_typeddict(tp):
            factory = None
        elif hasattr(tp, "model_construct"):
            factory = tp.model_construct  # already validated in Rust: skip pydantic validation
        else:
            factory = tp
        return ("model", fields, factory)
    raise TypeError(f"unsupported: {_type_name(tp)}")


def _type_name(tp: Any) -> str:
    return tp.__name__ if isinstance(tp, type) else repr(tp).replace("typing.", "")


_OPENAPI_CONSTRAINTS = {"ge": "minimum", "gt": "exclusiveMinimum", "le": "maximum", "lt": "exclusiveMaximum"}


def _openapi_schema(kind: Any) -> dict:
    if isinstance(kind, str):
        return {"int": {"type": "integer"}, "float": {"type": "number"}, "str": {"type": "string"},
                "bool": {"type": "boolean"}, "any": {}}[kind]
    if kind[0] == "list":
        return {"type": "array", "items": _openapi_schema(kind[1])}
    if kind[0] == "iso":
        return {"type": "string", "format": "date" if kind[1] == "date" else "date-time"}
    if kind[0] == "choice":
        values = kind[1]
        schema: dict = {"enum": values}
        if all(isinstance(v, str) for v in values):
            schema["type"] = "string"
        elif all(isinstance(v, int) for v in values):
            schema["type"] = "integer"
        return schema
    if kind[0] == "constrained":
        schema = dict(_openapi_schema(kind[1]))
        array = schema.get("type") == "array"
        for k, v in kind[2].items():
            if k in _OPENAPI_CONSTRAINTS:
                schema[_OPENAPI_CONSTRAINTS[k]] = v
            elif k == "min_length":
                schema["minItems" if array else "minLength"] = v
            elif k == "max_length":
                schema["maxItems" if array else "maxLength"] = v
        return schema
    return {
        "type": "object",
        "properties": {n: _openapi_schema(k) for n, k, _ in kind[1]},
        "required": [n for n, _, r in kind[1] if r],
    }


def _join_path(*parts: str) -> str:
    out = "".join(p.rstrip("/") if i < len(parts) - 1 else p for i, p in enumerate(parts) if p)
    return out if out.startswith("/") else "/" + out


def _wrap_output(handler: Callable, is_async: bool, model: Any, status_code: int | None, name: str) -> Callable:
    """Apply response_model (validate + keep only its fields, via pydantic) and the success status."""
    convert = None
    if model is not None:
        try:
            from pydantic import TypeAdapter
        except ImportError:
            raise SalamaError(f"{name}(): response_model needs pydantic; `pip install pydantic`") from None
        adapter = TypeAdapter(model)

        def convert(out: Any) -> Any:
            return adapter.dump_python(adapter.validate_python(out, from_attributes=True), mode="json")

    def finish(out: Any) -> Any:
        if isinstance(out, Response):
            return out
        if convert is not None:
            out = convert(out)
        if status_code and status_code != 200:
            return Response(content=out, status_code=status_code)
        return out

    if is_async:
        async def wrapped(**values):
            out = handler(**values)
            return finish(await out if inspect.isawaitable(out) else out)
    else:
        def wrapped(**values):
            return finish(handler(**values))
    return wrapped


class RawJSON:
    """JSON text that salama writes into the response as is (no re-encoding), alone or nested in
    dicts and lists. `Postgres.fetch_json()` returns one."""

    __slots__ = ("__salama_raw_json__",)

    def __init__(self, data: bytes):
        self.__salama_raw_json__ = bytes(data)

    def __bytes__(self) -> bytes:
        return self.__salama_raw_json__

    def __repr__(self) -> str:
        return f"RawJSON({self.__salama_raw_json__[:60]!r}...)"


class PgError(RuntimeError):
    """An error reported by Postgres. `sqlstate` is its five-character code ("23505" unique
    violation, "40001" serialization failure, "40P01" deadlock...), `constraint` the constraint
    named in the message when there is one. A subclass of RuntimeError (what was raised before)."""

    def __init__(self, message: str):
        super().__init__(message)
        m = re.search(r"\(SQLSTATE ([0-9A-Z]{5})\)\s*$", message)
        self.sqlstate: str | None = m.group(1) if m else None
        c = re.search(r'constraint "([^"]+)"', message)
        self.constraint: str | None = c.group(1) if c else None


#: SQLSTATEs after which running the whole transaction again can succeed
RETRYABLE = frozenset({"40001", "40P01"})


class DatabaseUnavailable(HTTPException):
    """The database could not be reached (down, restarting, no free connection in time).
    Raised by `Postgres` queries; answers 503 unless the handler catches it."""

    def __init__(self, reason: str = ""):
        super().__init__(503, "Database unavailable", headers={"retry-after": "5"})
        self.reason = reason

    def __str__(self) -> str:
        return f"database unavailable: {self.reason}"


_unavailable_logged = [0.0]


def _pg_resolve(fut, ok: int, value) -> None:
    if fut.done():  # cancelled meanwhile
        return
    if ok == 1:
        fut.set_result(value)
    elif ok == 2:
        now = time.monotonic()
        if now - _unavailable_logged[0] > 5:  # one line every 5 s, not one per request
            _unavailable_logged[0] = now
            print(f"salama: database unavailable: {value}", file=sys.stderr, flush=True)
        fut.set_exception(DatabaseUnavailable(value))
    else:
        if type(value) is RuntimeError and "(SQLSTATE " in str(value):
            value = PgError(str(value))
        fut.set_exception(value)


class Postgres:
    """A Postgres pool in Rust (tokio-postgres), shared by every thread and event loop of the process.

        db = Postgres("postgresql://user:pass@host/db", max_size=16)
        rows = await db.fetch("SELECT id, title FROM anime WHERE year = $1", 2024)   # list of dicts
        return await db.fetch_json("SELECT ...", ...)    # rows encoded as JSON in Rust (RawJSON)

    Works in any asyncio code (also FastAPI). Statements are prepared once per connection.
    Supported column types: bool, int2/4/8, float4/8, numeric (float, or exact Decimal with
    numeric="decimal"; Decimal parameters are always sent exactly), void (None), text, varchar,
    timestamptz/timestamp, date, json/jsonb, text[] and int[]; cast others in SQL (`::text`).
    Errors raise RuntimeError with the server's message and SQLSTATE."""

    def __init__(self, url: str, max_size: int = 16, numeric: str = "float"):
        """url: `postgresql://user:pass@host/db`, with TLS options as in libpq:
        `?sslmode=disable|prefer|require|verify-ca|verify-full&sslrootcert=ca.pem` (the default,
        prefer, encrypts when the server can but does not check who it is: use verify-full over a
        network). A bad option or CA file raises ValueError here, not at the first query.

        numeric="decimal": numeric columns come back as exact decimal.Decimal (and as exact
        numbers in fetch_json), as asyncpg does; the default "float" gives Python floats."""
        if numeric not in ("float", "decimal"):
            raise ValueError("numeric must be 'float' or 'decimal'")
        self._pool = salama_core.pg_pool(url, max_size, numeric == "decimal")

    _conn = None  # set on a Transaction: its queries run on that one connection

    def _q(self, mode: int, sql: str, args: tuple):
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        salama_core.pg_query(self._pool, mode, sql, args, loop, fut, _pg_resolve, self._conn)
        return fut

    async def executemany(self, sql: str, rows) -> int:
        """Runs one statement for each row of parameters, e.g.
        `await db.executemany("INSERT INTO views(anime_id, at) VALUES ($1, $2)", [(1, t), (2, t)])`.
        All rows go to the server at once (one round trip, not one per row) and are applied all or
        none. Returns the number of rows changed."""
        rows = [tuple(r) for r in rows]
        if not rows:
            return 0
        return await self._q(6, sql, (rows,))

    def transaction(self, isolation: str | None = None) -> "Transaction":
        """`async with db.transaction() as tx:` runs the queries made through `tx` on one
        connection, in one transaction: COMMIT at the end of the block, ROLLBACK if it raises.
        isolation: None (the server default, read committed), "repeatable read" or "serializable".
        Use `tx` inside the block, not `db`: `db` would take another connection."""
        return Transaction(self, isolation)

    async def run_in_transaction(self, fn, *args, isolation: str | None = None, retries: int = 10):
        """`await db.run_in_transaction(fn, *args)` calls `await fn(tx, *args)` in a transaction and
        returns its result. When Postgres aborts the transaction because of a concurrent one
        (serialization failure 40001, deadlock 40P01), it is rolled back and `fn` runs again, up to
        `retries` more times, after a short random pause. So `fn` must only touch the database
        through `tx` (and anything else it does must be safe to repeat)."""
        for attempt in range(retries + 1):
            try:
                async with self.transaction(isolation) as tx:
                    return await fn(tx, *args)
            except PgError as e:
                if e.sqlstate not in RETRYABLE or attempt == retries:
                    raise
            await asyncio.sleep(random.uniform(0, 0.002 * 2 ** min(attempt, 6)))

    async def fetch(self, sql: str, *args) -> list[dict]:
        return await self._q(0, sql, args)

    async def fetchrow(self, sql: str, *args) -> dict | None:
        return await self._q(1, sql, args)

    async def fetchval(self, sql: str, *args):
        return await self._q(2, sql, args)

    async def execute(self, sql: str, *args) -> int:
        """Runs the statement; returns the number of rows changed."""
        return await self._q(3, sql, args)

    async def fetch_json(self, sql: str, *args) -> RawJSON:
        """The rows as a JSON array, encoded in Rust without building Python objects."""
        return RawJSON(await self._q(4, sql, args))

    async def fetchrow_json(self, sql: str, *args) -> RawJSON:
        """The first row as a JSON object (`null` when there is none)."""
        return RawJSON(await self._q(5, sql, args))

    def loader(self, sql: str, *args, key: str = "id", many: bool = False, max_batch: int = 1000) -> "Loader":
        """Lookups by key that travel together: see `Loader`. `sql` takes the list of keys as $1
        (and `args`, when there are any, as $2, $3...):

            users = db.loader("SELECT id, name FROM users WHERE id = ANY($1)")
            user = await users.load(7)                      # dict or None"""
        return Loader(self, sql, args, key, many, max_batch)

    async def fetch_children(self, parents: list[dict], into: str, sql: str, *args, key: str,
                             parent_key: str = "id") -> list[dict]:
        """Adds to every parent the list of its child rows, with one query for all of them:

            posts = await db.fetch("SELECT id, title FROM posts LIMIT 50")
            await db.fetch_children(posts, "comments",
                "SELECT post_id, text FROM comments WHERE post_id = ANY($1) ORDER BY id", key="post_id")

        `key` is the child column that holds the parent's `parent_key`. Children keep the order of
        the query; a parent without any gets []. More arguments go to $2, $3... Returns `parents`."""
        keys = list(dict.fromkeys(p[parent_key] for p in parents if p[parent_key] is not None))
        groups = _by_key(await self.fetch(sql, keys, *args), key, True) if keys else {}
        for p in parents:
            p[into] = list(groups.get(p[parent_key], ()))  # a list of its own, also for equal keys
        return parents

    def status(self) -> dict:
        size, available, waiting = self._pool.status()
        return {"size": size, "available": available, "waiting": waiting}

    def close(self) -> None:
        self._pool.close()


def _by_key(rows: list[dict], key: str, many: bool) -> dict:
    """key value -> row, or -> list of rows."""
    if rows and key not in rows[0]:
        raise ValueError(f"the query must return the key column {key!r} (it returns {', '.join(rows[0])})")
    if not many:
        return {r[key]: r for r in rows}
    out: dict = {}
    for r in rows:
        out.setdefault(r[key], []).append(r)
    return out


class Loader:
    """Turns many lookups by key into one query (what GraphQL people call a DataLoader). Made by
    `db.loader(sql, key="id")`.

    `load(key)` calls made at about the same time, in one handler (`asyncio.gather`) or in different
    requests on the same event loop, are collected and sent as one `WHERE id = ANY($1)`. A key asked
    for several times is sent once. Nothing is remembered after the answer: the next `load` asks the
    database again, so there are no stale rows and one loader can live as long as the app.

    many=False: each key gives its row (dict), or None. many=True: the list of its rows, maybe [].
    Every caller gets dicts of its own, so changing them is safe. Keys are int or str, of the type
    the key column comes back as; load(None) is None (or []) without a query."""

    __slots__ = ("_db", "_sql", "_args", "_key", "_many", "_max", "_local")

    def __init__(self, db: "Postgres", sql: str, args: tuple, key: str, many: bool, max_batch: int):
        if "$1" not in sql:
            raise ValueError("a loader's SQL takes the list of keys as $1, e.g. WHERE id = ANY($1)")
        if max_batch < 1:
            raise ValueError("max_batch must be at least 1")
        self._db, self._sql, self._args, self._key, self._many, self._max = db, sql, args, key, many, max_batch
        self._local = threading.local()  # the open batch of each event loop (one per thread)

    def _enqueue(self, key) -> asyncio.Future:
        loop = asyncio.get_running_loop()
        if key is None:  # e.g. an optional foreign key
            fut = loop.create_future()
            fut.set_result([] if self._many else None)
            return fut
        batch = getattr(self._local, "batch", None)
        if batch is None or batch[0] is not loop or len(batch[1]) >= self._max:
            batch = self._local.batch = (loop, {})
            # runs after everything that is ready now, so all of it can join
            loop.call_soon(self._send, batch)
        fut = loop.create_future()
        batch[1].setdefault(key, []).append(fut)
        return fut

    def _send(self, batch: tuple) -> None:
        if getattr(self._local, "batch", None) is batch:
            self._local.batch = None
        _keep(batch[0].create_task(self._run(batch[1])))

    async def _run(self, waiting: dict) -> None:
        # nobody waits any more for keys whose callers were all cancelled
        waiting = {k: f for k, futs in waiting.items() if (f := [x for x in futs if not x.done()])}
        if not waiting:
            return
        try:
            found = _by_key(await self._db.fetch(self._sql, list(waiting), *self._args), self._key, self._many)
        except Exception as e:  # noqa: BLE001
            if len(waiting) > 1 and _bad_value(e):
                # one key that Postgres cannot take (too large, wrong type) must not fail the others
                await asyncio.gather(*(self._run({k: f}) for k, f in waiting.items()))
                return
            for futs in waiting.values():
                for f in futs:
                    if not f.done():
                        f.set_exception(e)
            return
        except BaseException:  # the loop is shutting down
            for futs in waiting.values():
                for f in futs:
                    f.cancel()
            raise
        for k, futs in waiting.items():
            row = found.get(k)
            for n, f in enumerate(futs):
                if self._many:
                    out = [dict(r) for r in row or ()] if n else row or []
                else:
                    out = dict(row) if n and row is not None else row
                if not f.done():
                    f.set_result(out)

    async def load(self, key):
        """The row of `key` (None when there is none), or its list of rows with many=True."""
        return await self._enqueue(key)

    async def load_many(self, keys) -> list:
        """`load` for each key, in the same order."""
        return await asyncio.gather(*map(self._enqueue, keys))


def _bad_value(e: Exception) -> bool:
    """The error is about a value in the query (then other values may be fine)."""
    if isinstance(e, PgError):
        return e.sqlstate is not None and e.sqlstate.startswith("22")  # data exception
    return type(e) is RuntimeError and str(e).startswith("parameter ")


class Transaction(Postgres):
    """See `Postgres.transaction()`. Has the same query methods as `Postgres`."""

    _ISOLATION = {None: "BEGIN", "read committed": "BEGIN ISOLATION LEVEL READ COMMITTED",
                  "repeatable read": "BEGIN ISOLATION LEVEL REPEATABLE READ",
                  "serializable": "BEGIN ISOLATION LEVEL SERIALIZABLE"}

    def __init__(self, db: Postgres, isolation: str | None = None):  # noqa: super().__init__ makes a pool
        if isolation not in self._ISOLATION:
            raise ValueError(f"isolation {isolation!r}: use None, 'read committed', 'repeatable read' or 'serializable'")
        self._pool, self._begin, self._conn = db._pool, self._ISOLATION[isolation], None

    async def __aenter__(self) -> "Transaction":
        if self._conn is not None:
            raise RuntimeError("this transaction is already open")
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        salama_core.pg_acquire(self._pool, loop, fut, _pg_resolve)
        self._conn = await fut
        try:
            await self.execute(self._begin)
        except BaseException:
            salama_core.pg_release(self._conn, True)
            self._conn = None
            raise
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        conn, clean = self._conn, False
        try:
            await self.execute("ROLLBACK" if exc_type else "COMMIT")
            clean = True
        finally:
            self._conn = None
            # a failed COMMIT/ROLLBACK or a cancellation leaves the connection in an unknown state
            salama_core.pg_release(conn, not clean)

    def transaction(self, isolation=None):
        raise RuntimeError("nested transactions are not supported: use SAVEPOINT")

    def close(self) -> None:
        raise RuntimeError("close() the Postgres pool, not a transaction")


class ResponseCache:
    """`app.cache`: the response cache of routes declared with `cache=SECONDS`.

    Each process has its own cache. With `workers=N`, invalidate() and clear() apply to this
    worker at once and are passed to the other workers through the master process (they apply
    it a fraction of a millisecond later; no extra service needed). The returned count is this
    process's only."""

    def invalidate(self, path: str | None = None, prefix: str | None = None) -> int:
        """Drop cached responses of `path` (all query strings) or of every path starting with
        `prefix`. Returns how many entries this process removed."""
        if path is None and prefix is None:
            raise ValueError("invalidate() needs path= or prefix= (use clear() to drop everything)")
        n = salama_core.cache_invalidate(path, prefix)
        _bus_send((path, prefix))
        return n

    def clear(self) -> int:
        """Drop every cached response (in every worker)."""
        n = salama_core.cache_invalidate(None, None)
        _bus_send((None, None))
        return n

    def stats(self) -> dict:
        """hits, misses, entries and bytes of this process's cache."""
        hits, misses, entries, size = salama_core.cache_stats()
        return {"hits": hits, "misses": misses, "entries": entries, "bytes": size}


class APIRouter:
    """Group routes under a prefix and tags, then `app.include_router(router)` (like FastAPI)."""

    def __init__(self, prefix: str = "", tags: list[str] | None = None):
        if prefix and not prefix.startswith("/"):
            raise SalamaError(f"APIRouter(prefix={prefix!r}): the prefix must start with '/'")
        self.prefix = prefix.rstrip("/")
        self.tags = list(tags or [])
        self._entries: list[tuple[str, str, Callable, dict]] = []

    def route(self, method: str, path: str, **kw) -> Callable[[Callable], Callable]:
        def decorator(fn: Callable) -> Callable:
            self._entries.append((method.upper(), path, fn, kw))
            return fn

        return decorator

    def get(self, path: str, **kw):
        return self.route("GET", path, **kw)

    def post(self, path: str, **kw):
        return self.route("POST", path, **kw)

    def put(self, path: str, **kw):
        return self.route("PUT", path, **kw)

    def patch(self, path: str, **kw):
        return self.route("PATCH", path, **kw)

    def delete(self, path: str, **kw):
        return self.route("DELETE", path, **kw)

    def include_router(self, router: "APIRouter", prefix: str = "", tags: list[str] | None = None) -> None:
        for method, path, fn, kw in router._entries:
            if method == "WEBSOCKET":
                self._entries.append((method, _join_path(prefix, router.prefix, path), fn, kw))
                continue
            route_tags = list(tags or []) + router.tags + list(kw.get("tags") or [])
            self._entries.append((method, _join_path(prefix, router.prefix, path), fn, {**kw, "tags": route_tags}))

    def websocket(self, path: str, **kw):
        """Like Salama.websocket."""
        def decorator(fn: Callable) -> Callable:
            self._entries.append(("WEBSOCKET", path, fn, kw))
            return fn
        return decorator


class Salama:
    def __init__(self, title: str = "Salama API", version: str = "0.0.1", lifespan: Callable | None = None,
                 cache_max_bytes: int = 64 * 1024 * 1024, cache_entry_max_bytes: int = 1024 * 1024,
                 max_body_bytes: int = 16 * 1024 * 1024, header_timeout: float = 30.0, body_timeout: float = 60.0,
                 max_connections: int = 10_000):
        """lifespan: like FastAPI's, an async context manager factory `lifespan(app)`; code before
        `yield` runs at start-up and code after it at shutdown. salama enters it once on *every*
        event loop (per-loop resources such as database pools belong there).

        cache_max_bytes / cache_entry_max_bytes: limits of the response cache (routes with `cache=`),
        per process.

        Limits (answered in Rust): request bodies over `max_body_bytes` get 413; a client must send
        its headers within `header_timeout` seconds (this also closes idle keep-alive connections)
        and its body within `body_timeout` (else 408); at most `max_connections` are served at
        once, more wait in the listen queue."""
        self.title = title
        self._limits = (int(max_body_bytes), float(header_timeout), float(body_timeout), int(max_connections))
        self.cache = ResponseCache()
        self._cache_limits = (int(cache_max_bytes), int(cache_entry_max_bytes))
        self.version = version
        self._routes: list[tuple] = []
        self._loop_startup: list[Callable] = []
        self._loop_shutdown: list[Callable] = []
        self._shutdown: list[Callable] = []
        self._lifespan = lifespan
        self._middleware: list[Callable] = []
        self._cors: tuple | None = None
        self._meta: dict[tuple[str, str], dict] = {}
        self._statics: list[tuple[str, str, str]] = []
        self._images: list[tuple] = []
        self._gzip: tuple[int, int] | None = None
        self._module = sys._getframe(1).f_globals.get("__name__", "__main__")

    def __reduce__(self):
        # Worker processes re-import the app module and look the app up by name.
        mod = sys.modules.get(self._module)
        for name, value in vars(mod or object()).items():
            if value is self:
                return (_find_app, (self._module, name))
        raise pickle.PicklingError("app.run(workers=N) needs the app defined at module level")

    # -- route registration -------------------------------------------------
    def route(self, method: str, path: str, *, response_model: Any = None, status_code: int | None = None,
              tags: list[str] | None = None, summary: str | None = None, cache: float | None = None,
              vary: list[str] | None = None) -> Callable[[Callable], Callable]:
        """Register a handler. `response_model` filters and serializes the result (and documents it),
        `status_code` is the success status (e.g. 201), `tags` group routes in /docs.

        `cache=SECONDS` (GET only) keeps 200 responses in memory, keyed by path + query (+ the
        request headers named in `vary`), and answers repeats from Rust without running Python.
        Requests with Authorization or Cookie skip the cache unless that header is in `vary`."""
        if cache is not None:
            if method.upper() != "GET":
                raise SalamaError(f"{method.upper()} {path}: cache= works only on GET routes")
            if not cache > 0:
                raise SalamaError(f"{method.upper()} {path}: cache={cache!r} must be a number of seconds > 0")
        vary_list = [str(h).lower() for h in (vary or [])]
        if vary_list and cache is None:
            raise SalamaError(f"{method.upper()} {path}: vary= needs cache=SECONDS")

        def decorator(fn: Callable) -> Callable:
            shape = _PATH_PARAM.sub("{}", path)
            for m, p, *_, other in self._routes:
                if m == method.upper() and _PATH_PARAM.sub("{}", p) == shape:
                    raise SalamaError(f"{fn.__name__}(): {method.upper()} {path} is already handled by {other}(); "
                                    f"remove one of them or give it a different path")
            plan, deps = self._plan(path, fn)
            if cache is not None:
                # a cached answer is served to every caller: it may depend only on path, query and vary headers
                for n, src, *_ in plan:
                    if src == "request":
                        raise SalamaError(f"{fn.__name__}(): cache= cannot be used with a Request parameter "
                                        f"('{n}'): the cached answer would ignore what the handler reads from it")
                    hname = n.replace("_", "-").lower()
                    if (src == "header" and hname not in {v.lower() for v in vary_list}
                            and hname not in ("authorization", "cookie", "proxy-authorization")):
                        raise SalamaError(f"{fn.__name__}(): cache= with header parameter '{n}': add "
                                        f"vary=[{n.replace('_', '-')!r}] so each value gets its own cached answer "
                                        f"(Authorization and Cookie requests are never cached)")
            got = {n for n, src, *_ in plan if src == "path"}
            for missing in sorted(set(_PATH_PARAM.findall(path)) - got):
                raise SalamaError(f"{fn.__name__}(): the path {path!r} has {{{missing}}} but the function has no "
                                f"parameter '{missing}'; add `{missing}: str` (or int) to {fn.__name__}()")
            handler = fn
            is_async = inspect.iscoroutinefunction(fn)
            if deps:
                handler, is_async = self._with_dependencies(fn, deps)
            out_kind = None
            if response_model is not None:
                try:
                    out_kind = _kind(response_model)
                except TypeError as e:
                    raise SalamaError(f"{fn.__name__}(): response_model={_type_name(response_model)} is not supported "
                                    f"({e}). Use {_SUPPORTED_TYPES}") from None
            if response_model is not None or (status_code or 200) != 200:
                handler = _wrap_output(handler, is_async, response_model, status_code, fn.__name__)
            self._routes.append((method.upper(), path, handler, plan, is_async, fn.__name__))
            self._meta[(method.upper(), path)] = {
                "tags": list(tags or []), "summary": summary, "status_code": status_code or 200,
                "response": out_kind, "doc": inspect.getdoc(fn),
                "cache": float(cache or 0), "vary": vary_list,
            }
            return fn

        return decorator

    def get(self, path: str, **kw):
        return self.route("GET", path, **kw)

    def post(self, path: str, **kw):
        return self.route("POST", path, **kw)

    def put(self, path: str, **kw):
        return self.route("PUT", path, **kw)

    def patch(self, path: str, **kw):
        return self.route("PATCH", path, **kw)

    def delete(self, path: str, **kw):
        return self.route("DELETE", path, **kw)

    def websocket(self, path: str, *, max_message: int = 1 << 20, queue: int = 256, slow: str = "drop",
                  ping_interval: float = 20, idle_timeout: float = 60, origins: list[str] | None = None,
                  inbox: int = 64):
        """Register a WebSocket handler: `async def handler(ws: WebSocket, ...)`. Path, query
        and header parameters work as in other routes (checked before the handler runs).

        - max_message: bytes; a bigger message closes the connection (1009)
        - queue: outgoing messages waiting for this client; when full, `slow` decides:
          "drop" (default) the new message is dropped (live data: the next one replaces it),
          "close" the client is disconnected (1008), "wait" send_*() waits for room
          (publish() never waits: a full subscriber misses that message)
        - ping_interval: seconds between pings; idle_timeout: close after this long without
          anything from the client (0 = never)
        - origins: allowed Origin headers (browser clients), e.g. ["https://example.com"];
          None = any
        - inbox: received messages waiting for the handler; when full Rust stops reading, so
          a fast sender is slowed by TCP instead of filling memory"""
        if slow not in ("drop", "close", "wait"):
            raise SalamaError(f"websocket {path}: slow={slow!r}: use 'drop', 'close' or 'wait'")
        spec = (int(max_message), int(queue), slow, float(ping_interval or 0), float(idle_timeout or 0),
                [o.lower() for o in (origins or [])], int(inbox))

        def decorator(fn: Callable) -> Callable:
            if not inspect.iscoroutinefunction(fn):
                raise SalamaError(f"{fn.__name__}(): a websocket handler must be `async def`")
            hints = typing.get_type_hints(fn)
            ws_names = [n for n in inspect.signature(fn).parameters
                        if _unwrap_optional(hints.get(n, str))[0] is WebSocket]
            if not ws_names:
                raise SalamaError(f"{fn.__name__}(): add a parameter `ws: WebSocket` to the websocket handler")
            for m, p, *_, other in self._routes:
                if m == "WEBSOCKET" and p == path:
                    raise SalamaError(f"{fn.__name__}(): websocket {path} is already handled by {other}()")
            plan, deps = self._plan(path, fn)
            handler = fn
            if deps:
                handler, _ = self._with_dependencies(fn, deps)

            async def ws_handler(**kw):
                for n in ws_names:
                    kw[n] = WebSocket(kw[n])
                try:
                    await handler(**kw)
                except WebSocketDisconnect:  # the client left: a normal end, as in Starlette
                    pass

            self._routes.append(("WEBSOCKET", path, ws_handler, plan, True, fn.__name__))
            self._meta[("WEBSOCKET", path)] = {"tags": [], "summary": None, "status_code": 101, "response": None,
                                               "doc": inspect.getdoc(fn), "cache": 0.0, "vary": [], "ws": spec}
            return fn

        return decorator

    def include_router(self, router: "APIRouter", prefix: str = "", tags: list[str] | None = None) -> None:
        """Add every route of `router` (like FastAPI's app.include_router)."""
        for method, path, fn, kw in router._entries:
            full = _join_path(prefix, router.prefix, path)
            if method == "WEBSOCKET":
                self.websocket(full, **kw)(fn)
                continue
            route_tags = list(tags or []) + router.tags + list(kw.get("tags") or [])
            self.route(method, full, **{**kw, "tags": route_tags})(fn)

    def mount_static(self, path: str = "/", directory: str = "static", index: str = "index.html") -> None:
        """Serve the files in `directory` at `path` from Rust (only where no route matches).

        A relative `directory` is relative to the file that calls mount_static. Sends
        Content-Type, ETag and Last-Modified, answers 304 when unchanged, and serves
        `index` for folders (so "/" gives index.html)."""
        folder = _FsPath(directory)
        if not folder.is_absolute():
            caller = sys._getframe(1).f_globals.get("__file__")
            folder = (_FsPath(caller).resolve().parent if caller else _FsPath.cwd()) / folder
        if not folder.is_dir():
            raise SalamaError(f"mount_static({path!r}, {directory!r}): folder {folder} does not exist; "
                            f"create it or fix the path")
        prefix = "/" + path.strip("/")
        self._statics.append((prefix if prefix == "/" else prefix, str(folder.resolve()), index))

    def images(self, path: str = "/img", directory: str | None = None, sources: list[str] = (),
               cache_dir: str | None = ".salama-image-cache", memory_mb: int = 64,
               max_pixels: int = 40_000_000, max_source_mb: int = 20) -> None:
        """Serve optimised images at `path`, made and cached in Rust.

            app.images("/img", directory="images", sources=["s4.anilist.co"])

        `/img/<file>?w=300` is a file under `directory`; `/img/<host>/<path>?w=300` is
        `https://<host>/<path>` for a host in `sources` (fetched once, kept in `cache_dir`).
        Width is rounded up to a fixed list and never enlarges; the format follows the
        browser's Accept header; EXIF rotation applied; results cached in memory
        (`memory_mb`) and on disk; ETag/304; `?v=...` in the URL makes it cacheable for a
        year. Images over `max_pixels` or `max_source_mb` get 413.
        Pages: `salama.img_tag(...)` in Python, or `<script src="/_salama/img.js">` and
        `salamaImg(src, {width, height, alt})` in JavaScript (srcset, sizes, lazy loading)."""
        from . import images as _img

        caller = sys._getframe(1).f_globals.get("__file__")
        base = _FsPath(caller).resolve().parent if caller else _FsPath.cwd()

        def resolve(d):
            d = _FsPath(d)
            return d if d.is_absolute() else base / d

        folder = None
        if directory is not None:
            folder = resolve(directory)
            if not folder.is_dir():
                raise SalamaError(f"images({path!r}, directory={directory!r}): folder {folder} does not exist")
            folder = str(folder.resolve())
        for h in sources:
            if not h or "/" in h or ":" in h or h.lower() != h.strip().lower():
                raise SalamaError(f"images(sources=...): {h!r} must be a bare host name like 's4.anilist.co'")
        if folder is None and not sources:
            raise SalamaError("images() needs directory= or sources=")
        prefix = "/" + path.strip("/")
        fetch = _img.make_fetcher(sources) if sources else None
        self._images.append((prefix, folder, [h.lower() for h in sources],
                             str(resolve(cache_dir)) if cache_dir else None, fetch,
                             int(max_pixels), int(max_source_mb) * 1024 * 1024, int(memory_mb) * 1024 * 1024))
        if not any(r[1] == "/_salama/img.js" for r in self._routes):
            js = _img.JS_HELPER.replace("%PREFIX%", prefix)

            @self.get("/_salama/img.js", cache=3600)
            def _salama_img_js():
                return Response(body=js, media_type="text/javascript; charset=utf-8",
                                headers={"cache-control": "public, max-age=3600"})

    def add_gzip(self, minimum_size: int = 1000, compresslevel: int = 6) -> None:
        """Compress responses of at least `minimum_size` bytes (JSON, text, HTML, JS, CSS, SVG)
        with gzip in Rust when the client sends `Accept-Encoding: gzip`."""
        self._gzip = (int(minimum_size), int(compresslevel))

    def add_cors(self, allow_origins: list[str], allow_methods: list[str] = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"),
                 allow_headers: list[str] = ("*",), allow_credentials: bool = False, max_age: int = 600) -> None:
        """Native CORS: preflight answered in Rust, headers added in Rust."""
        if allow_credentials and "*" in allow_origins:
            raise SalamaError("add_cors(allow_origins=['*'], allow_credentials=True) would let any website read "
                            "responses of logged-in users; list the allowed origins instead")
        self._cors = (list(allow_origins), list(allow_methods), list(allow_headers), allow_credentials, max_age)

    def middleware(self, kind: str = "http") -> Callable[[Callable], Callable]:
        """FastAPI-style middleware: `(request, call_next) -> Response`.

        Runs in Python around the handler, after Rust routing and validation
        (so 404 / 422 responses do not pass through it). Use `async def` if any
        route is `async def`.
        """
        if kind != "http":
            raise ValueError("only 'http' middleware is supported")

        def decorator(fn: Callable) -> Callable:
            self._middleware.append(fn)
            return fn

        return decorator

    def _with_middleware(self, route: tuple) -> tuple:
        method, path, handler, plan, is_async, name = route
        req_name = next((n for n, src, *_ in plan if src == "request"), None)
        hidden = req_name is None
        if hidden:
            plan = plan + [(_REQ, "request", "any", False, None)]
            req_name = _REQ
        mws = list(reversed(self._middleware))
        any_async_mw = any(inspect.iscoroutinefunction(m) for m in mws)
        if is_async:
            for m in mws:
                if not inspect.iscoroutinefunction(m):
                    raise SalamaError(f"middleware {m.__name__}() is a plain `def`, but route {name}() is `async def`; "
                                    f"write it as `async def {m.__name__}(request, call_next)` and "
                                    f"`await call_next(request)`")

        def to_response(out: Any) -> Response:
            return out if isinstance(out, Response) else Response(content=out)

        if is_async or any_async_mw:
            async def wrapped(**values):
                request = values.pop(req_name) if hidden else values[req_name]

                async def endpoint(_req):
                    try:
                        out = handler(**values)
                        if inspect.isawaitable(out):
                            out = await out
                    except HTTPException as e:
                        return e._salama_as_response()
                    return to_response(out)

                call = endpoint
                for mw in mws:
                    call = (lambda m, n: (lambda r: m(r, n)))(mw, call)
                return await call(request)

            return (method, path, wrapped, plan, True, name)

        def wrapped_sync(**values):
            request = values.pop(req_name) if hidden else values[req_name]

            def endpoint(_req):
                try:
                    return to_response(handler(**values))
                except HTTPException as e:
                    return e._salama_as_response()

            call = endpoint
            for mw in mws:
                call = (lambda m, n: (lambda r: m(r, n)))(mw, call)
            return call(request)

        return (method, path, wrapped_sync, plan, False, name)

    def on_loop_startup(self, fn: Callable) -> Callable:
        """Register `async def fn()` to run once on every event loop before serving
        (e.g. to create a per-loop database pool)."""
        self._loop_startup.append(fn)
        return fn

    def on_loop_shutdown(self, fn: Callable) -> Callable:
        """Register `async def fn()` to run on every event loop when the server stops
        (e.g. to close that loop's database pool)."""
        self._loop_shutdown.append(fn)
        return fn

    def on_shutdown(self, fn: Callable) -> Callable:
        """Register `fn()` (def or async def) to run once per process after the server stops."""
        self._shutdown.append(fn)
        return fn

    def _plan(self, path: str, fn: Callable, plan: list | None = None, seen: set | None = None):
        """Build the request plan: (name, source, kind, required, default) per parameter.

        Parameters of dependencies are merged into the same plan (shared by name,
        as in FastAPI). Returns (plan, {param name: _Dep}).
        """
        plan = [] if plan is None else plan
        seen = set() if seen is None else seen
        path_names = set(_PATH_PARAM.findall(path))
        hints = typing.get_type_hints(fn, include_extras=True)
        deps: dict[str, _Dep] = {}
        for name, p in inspect.signature(fn).parameters.items():
            default = p.default
            tp = hints.get(name, str)
            # FastAPI's Annotated style: `x: Annotated[int, Query(ge=1)] = 1`, `db: Annotated[Pool, Depends(get_db)]`
            meta = typing.get_args(tp)[1:] if typing.get_origin(tp) is typing.Annotated else ()
            dep = default if isinstance(default, Depends) else next((m for m in meta if isinstance(m, Depends)), None)
            if dep is not None:
                _, sub = self._plan(path, dep.dependency, plan, seen)
                dep_fn = dep.dependency
                args = [n for n in inspect.signature(dep_fn).parameters if n not in sub]
                deps[name] = _Dep(dep_fn, args, sub)
                continue
            if name in seen:
                continue
            seen.add(name)
            inner, optional = _unwrap_optional(tp)
            if inner is Request or inner is WebSocket:
                plan.append((name, "request", "any", False, None))
                continue
            source = None
            marker = next((m for m in meta if isinstance(m, _Marker)), None)
            extra: dict = {}
            if isinstance(default, _Marker):
                marker = default
                default = default.default
                extra = _constraints([marker])  # not part of the type hint, so add them here
            if marker is not None:
                source = marker.source
            if source is None:
                if name in path_names:
                    source = "path"
                elif _is_model(inner) or typing.get_origin(inner) is list or inner is list:
                    source = "body"
                else:
                    source = "query"
            has_default = default is not inspect.Parameter.empty
            required = not has_default and not optional
            try:
                kind = _constrain(_kind(tp), extra)
            except TypeError as e:
                raise SalamaError(f"{getattr(fn, '__name__', fn)}(): parameter '{name}' has type {_type_name(tp)}, "
                                f"which Salama does not support yet ({e}). Use {_SUPPORTED_TYPES}") from None
            plan.append((name, source, kind, required, default if has_default else None))
        return plan, deps

    @staticmethod
    def _with_dependencies(fn: Callable, deps: dict[str, _Dep]) -> tuple[Callable, bool]:
        """Wrap `fn` so dependencies are resolved (once per request) before it runs."""
        sig_names = [n for n in inspect.signature(fn).parameters if n not in deps]

        def any_async(ds: dict[str, _Dep]) -> bool:
            return any(d.is_async or any_async(d.deps) for d in ds.values())

        is_async = inspect.iscoroutinefunction(fn) or any_async(deps)

        if not is_async:
            def resolve(d: _Dep, values: dict, cache: dict, cleanup: list):
                if d.fn in cache:
                    return cache[d.fn]
                kw = {n: values[n] for n in d.args}
                for n, sub in d.deps.items():
                    kw[n] = resolve(sub, values, cache, cleanup)
                if d.is_gen:
                    gen = d.fn(**kw)
                    result = next(gen)
                    cleanup.append(gen)
                else:
                    result = d.fn(**kw)
                cache[d.fn] = result
                return result

            def sync_handler(**values):
                cache: dict = {}
                cleanup: list = []
                exc = None
                try:
                    kw = {n: values[n] for n in sig_names}
                    for n, d in deps.items():
                        kw[n] = resolve(d, values, cache, cleanup)
                    return fn(**kw)
                except BaseException as e:
                    exc = e
                    raise
                finally:
                    _finish_deps(cleanup, exc)

            return sync_handler, False

        async def aresolve(d: _Dep, values: dict, cache: dict, cleanup: list):
            if d.fn in cache:
                return cache[d.fn]
            kw = {n: values[n] for n in d.args}
            for n, sub in d.deps.items():
                kw[n] = await aresolve(sub, values, cache, cleanup)
            if d.is_agen:
                gen = d.fn(**kw)
                result = await gen.__anext__()
                cleanup.append(gen)
            elif d.is_gen:
                gen = d.fn(**kw)
                result = next(gen)
                cleanup.append(gen)
            elif d.is_async:
                result = await d.fn(**kw)
            else:
                result = d.fn(**kw)
            cache[d.fn] = result
            return result

        async def async_handler(**values):
            cache: dict = {}
            cleanup: list = []
            exc = None
            try:
                kw = {n: values[n] for n in sig_names}
                for n, d in deps.items():
                    kw[n] = await aresolve(d, values, cache, cleanup)
                out = fn(**kw)
                return await out if inspect.isawaitable(out) else out
            except BaseException as e:
                exc = e
                raise
            finally:
                await _afinish_deps(cleanup, exc)

        return async_handler, True

    # -- OpenAPI from the same plan ----------------------------------------
    def openapi(self) -> dict:
        paths: dict[str, dict] = {}
        for method, path, _, plan, _, name in self._routes:
            if method == "WEBSOCKET":  # not part of OpenAPI
                continue
            meta = self._meta.get((method, path), {})
            code = str(meta.get("status_code", 200))
            ok: dict[str, Any] = {"description": http.HTTPStatus(int(code)).phrase if code.isdigit() else "OK"}
            if meta.get("response") is not None:
                ok["content"] = {"application/json": {"schema": _openapi_schema(meta["response"])}}
            op: dict[str, Any] = {"operationId": name, "responses": {code: ok}}
            if any(s != "request" for _, s, *_ in plan):
                op["responses"]["422"] = {"description": "Validation Error"}
            if meta.get("tags"):
                op["tags"] = meta["tags"]
            doc = meta.get("doc")
            if meta.get("summary") or doc:
                op["summary"] = meta.get("summary") or doc.splitlines()[0]
            if doc:
                op["description"] = doc
            params = [
                {"name": n, "in": s, "required": r or s == "path", "schema": _openapi_schema(k)}
                for n, s, k, r, _ in plan
                if s not in ("body", "request") and not n.startswith("__")
            ]
            if params:
                op["parameters"] = params
            body = [(n, k) for n, s, k, _, _ in plan if s == "body"]
            if body:
                op["requestBody"] = {
                    "required": True,
                    "content": {"application/json": {"schema": _openapi_schema(body[0][1])}},
                }
            paths.setdefault(path, {})[method.lower()] = op
        return {"openapi": "3.1.0", "info": {"title": self.title, "version": self.version}, "paths": paths}

    # -- run -----------------------------------------------------------------
    def run(self, host: str = "127.0.0.1", port: int = 8000, threads: int = 0, loops: int = 0,
            workers: int = 1) -> None:
        """Serve.

        threads: Rust threads per process (0 = one per CPU, or 1 when workers > 1)
        loops:   asyncio loop threads for `async def` routes (0 = auto)
        workers: processes sharing one listening socket. Useful with the GIL;
                 on free-threaded Python one process with many threads is faster.

        The port opens once the startup hooks (lifespan, on_loop_startup) have finished, in every
        worker: until then clients are refused, instead of waiting for e.g. a model to load.
        """
        self._check_middleware()
        sock = _bind(host, port)
        if workers <= 1:
            if threading.current_thread() is threading.main_thread():
                import signal

                def on_term(*_):  # SIGTERM (e.g. docker stop, systemd): stop like Ctrl+C, run shutdown hooks
                    raise KeyboardInterrupt

                signal.signal(signal.SIGTERM, on_term)

            def on_ready() -> socket.socket:
                _listen(sock, host, port)
                return sock

            try:
                self._serve(host, port, threads, loops, on_ready, banner=True)
            except KeyboardInterrupt:  # Ctrl+C: stop quietly, like uvicorn
                pass
            finally:
                sock.close()  # does nothing once the server has taken it over
            return
        ctx = multiprocessing.get_context("spawn")
        share = sys.platform == "win32"  # how workers get the socket, see _worker_main
        pipes = [ctx.Pipe() for _ in range(workers)]  # (worker end, master end), see _worker_main
        buses = [ctx.Pipe() for _ in range(workers)]  # cache invalidations: (master end, worker end)
        procs = [ctx.Process(target=_worker_main, args=(self, None if share else sock, host, port, threads or 1, loops, r, wb),
                             daemon=True)
                 for (r, _w), (_mb, wb) in zip(pipes, buses)]
        for p in procs:
            p.start()
        for (r, _w), (_mb, wb) in zip(pipes, buses):
            r.close()
            wb.close()
        relay_stop = threading.Event()
        threading.Thread(target=_bus_relay, args=([mb for mb, _ in buses], relay_stop), daemon=True,
                         name="salama-cache-relay").start()
        import signal

        def on_term(*_):
            raise KeyboardInterrupt

        signal.signal(signal.SIGTERM, on_term)
        try:
            ready = _wait_ready([w for _r, w in pipes])
            if not ready:
                raise SalamaError("no worker process could start; the error is printed above")
            _listen(sock, host, port)
            for p, (_r, w) in zip(procs, pipes):
                if w not in ready:
                    continue
                try:
                    w.send(sock.share(p.pid) if share else b"")
                except OSError:  # exited since
                    pass
            print(f"Salama master: {workers} worker processes on http://{host}:{port}  "
                  f"(docs: http://{host}:{port}/docs)")
            for p in procs:
                p.join()
        except KeyboardInterrupt:
            pass
        finally:
            for _r, w in pipes:  # workers run their shutdown hooks, then exit
                w.close()
            deadline = time.monotonic() + 15
            for p in procs:
                p.join(max(0.0, deadline - time.monotonic()))
            for p in procs:
                if p.is_alive():
                    p.terminate()
            relay_stop.set()
            sock.close()

    def _check_middleware(self) -> None:
        """Raise SalamaError for middleware/route mismatches before any process starts."""
        for r in self._routes:
            if self._middleware:
                self._with_middleware(r)

    def _serve(self, host: str, port: int, threads: int, loops: int, on_ready: Callable[[], socket.socket],
               banner: bool = False) -> None:
        """Run the startup hooks, call on_ready (opens the port, returns the listening socket), then serve."""
        spec = self.openapi()
        routes = [r for r in self._routes]
        if self._middleware:
            cached = [p for (m, p), meta in self._meta.items() if meta.get("cache")]
            if cached:
                print(f"salama: warning: middleware does not run for answers served from the response cache "
                      f"({', '.join(cached[:3])}{'...' if len(cached) > 3 else ''}); do not rely on middleware "
                      f"for access control on cache= routes", file=sys.stderr)
            routes = [r if r[0] == "WEBSOCKET" else self._with_middleware(r) for r in routes]
        routes = [(*r[:5], self._meta.get((r[0], r[1]), {}).get("cache", 0.0),
                   self._meta.get((r[0], r[1]), {}).get("vary", []),
                   self._meta.get((r[0], r[1]), {}).get("ws")) for r in routes]
        salama_core.cache_configure(*self._cache_limits)
        taken = {(r[0], r[1]) for r in routes}
        if ("GET", "/openapi.json") not in taken:
            routes.append(("GET", "/openapi.json", lambda: spec, [], False))
        if ("GET", "/docs") not in taken:
            docs = HTMLResponse(_DOCS_HTML.format(title=self.title))
            routes.append(("GET", "/docs", lambda: docs, [], False))
        needs_loops = any(r[4] for r in routes) or bool(self._loop_startup or self._loop_shutdown or self._lifespan)
        gil = getattr(sys, "_is_gil_enabled", lambda: True)()
        # With the GIL, extra loop threads only fight over it (measured: 2 loops were
        # ~30% slower than 1), so default to one loop; free-threaded: one per thread.
        default_loops = 1 if gil else (threads or os.cpu_count() or 1)
        nloops = (loops or default_loops) if needs_loops else 0
        event_loops: list = []
        try:
            # inside try: if loop k fails to start, the loops already started still shut down
            for i in range(nloops):
                event_loops.append(self._start_loop(i))
            salama_core.images_configure(self._images)
            sock = on_ready()
            if banner:
                print(f"Salama serving {len(self._routes)} routes on http://{host}:{port} "
                      f"(threads={threads or 'auto'}, event loops={nloops})  docs: http://{host}:{port}/docs")
            salama_core.serve(routes, host, port, threads, event_loops, _submit, self._cors, sock.detach(),
                            self._statics, self._gzip, self._limits)
        finally:
            _STOPPING.set()
            import signal

            main = threading.current_thread() is threading.main_thread()
            old_sigint = signal.signal(signal.SIGINT, signal.SIG_IGN) if main else None  # let the hooks finish
            for loop in event_loops:
                try:
                    asyncio.run_coroutine_threadsafe(self._loop_exit(), loop).result(timeout=15)
                except Exception as e:  # report, but keep shutting down
                    print(f"salama: shutdown hook failed: {e!r}", file=sys.stderr)
                loop.call_soon_threadsafe(loop.stop)
            for fn in self._shutdown:
                try:
                    out = fn()
                    if inspect.isawaitable(out):
                        asyncio.run(out)
                except Exception as e:
                    print(f"salama: on_shutdown hook failed: {e!r}", file=sys.stderr)
            if main:
                signal.signal(signal.SIGINT, old_sigint)

    async def _loop_exit(self) -> None:
        """Runs on each event loop at shutdown: on_loop_shutdown hooks, then the lifespan exit."""
        for fn in self._loop_shutdown:
            await fn()
        cm = _LIFESPANS.pop(asyncio.get_running_loop(), None)
        if cm is not None:
            await cm.__aexit__(None, None, None)

    def _start_loop(self, i: int) -> asyncio.AbstractEventLoop:
        try:
            import uvloop  # optional, faster loop (not available on Windows)

            loop = uvloop.new_event_loop()
        except ImportError:
            loop = asyncio.new_event_loop()
        if os.environ.get("SALAMA_EAGER", "1") != "0":
            # a handler that finishes without waiting (cache hit, validation error) completes
            # inside create_task, without another trip through the loop
            loop.set_task_factory(asyncio.eager_task_factory)
        if os.environ.get("SALAMA_BATCH", "1") != "0":
            _INBOXES[loop] = _Inbox(loop)
        _LOOPS.append(loop)
        ready = threading.Event()
        error: list[BaseException] = []

        def main() -> None:
            asyncio.set_event_loop(loop)
            try:
                for fn in self._loop_startup:
                    loop.run_until_complete(fn())
                if self._lifespan is not None:
                    cm = self._lifespan(self)
                    loop.run_until_complete(cm.__aenter__())
                    _LIFESPANS[loop] = cm
            except BaseException as e:  # surface startup errors to the caller
                error.append(e)
                ready.set()
                return
            ready.set()
            loop.run_forever()

        threading.Thread(target=main, name=f"salama-loop-{i}", daemon=True).start()
        ready.wait()
        if error:
            raise error[0]
        return loop
