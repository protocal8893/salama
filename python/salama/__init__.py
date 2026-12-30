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
import concurrent.futures
import collections
import contextvars
import dataclasses
import datetime
import difflib
import enum
import functools
import html
import http
import inspect
import io
import mimetypes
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
import types as _types  # salama.types is another module
import typing
import warnings
from urllib.parse import quote as _quote
from pathlib import Path as _FsPath
from typing import Any, Callable

from . import salama_core, status
from .datastructures import URL, Address, AppState, Body as _Body, Headers, QueryParams, State, URLPath, awaitable, _STARTING
from .salama_core import Request
from .images import image_url, img_tag

try:
    from importlib.metadata import version as _version

    __version__ = _version("salama")
except Exception:  # running from a source checkout
    __version__ = "0.0.0"

__all__ = ["img_tag", "image_url", "Salama", "ResponseCache", "Postgres", "Transaction", "Loader", "PgError", "DatabaseUnavailable", "RawJSON", "Query", "Header", "Depends", "Request", "Response", "JSONResponse", "PlainTextResponse",
           "StreamingResponse", "EventSourceResponse", "ProxyStream", "format_sse",
           "WebSocket", "WebSocketDisconnect", "WebSocketException", "NoMatchFound", "publish", "topics", "websocket_stats",
           "HTMLResponse", "SalamaError", "HTTPException", "APIRouter", "Path",
           "Body", "Cookie", "Form", "File", "UploadFile", "FormData", "Security", "SecurityScopes", "BackgroundTasks", "RedirectResponse", "FileResponse", "RequestValidationError", "status"]

_REQ = "__salama_request__"  # hidden plan parameter used by middleware
_WS_VIA: contextvars.ContextVar = contextvars.ContextVar("salama_ws", default=None)  # (receive, send) of ASGI middleware


class Response:
    """Return this from a handler (or middleware) to control status and headers.

    `content` is JSON-encoded in Rust, but a `str` is sent as text and `bytes` as they are, like `body`.
    """

    __salama_response__ = True

    def __init__(self, content: Any = ..., status_code: int = 200, headers: dict | None = None,
                 media_type: str | None = None, body: bytes | str | None = None, background: Any = None):
        self.background = background  # a BackgroundTask or BackgroundTasks; starts once the answer is ready
        if content is ...:  # Response(status_code=202): nothing to send
            content, body = None, b"" if body is None else body
        elif isinstance(content, (bytes, bytearray, memoryview)) and body is None:
            content, body = None, bytes(content)
        self.content = content
        self.status_code = status_code
        self.headers = Headers(headers)
        self.media_type = media_type  # Rust adds the charset of a text
        self._body = body
        self._cookies: list[str] = []

    @property
    def body(self) -> bytes:
        """What is sent. Set it to send something else."""
        b = self._body
        if b is None:  # Rust encodes the content when the response is sent; this is for code that looks before that
            return salama_core.response_parts(self)[2]
        return b.encode() if isinstance(b, str) else b

    @property
    def raw_headers(self) -> tuple[tuple[bytes, bytes], ...]:
        """The headers as they are sent, cookies too. Change them with `headers` and `set_cookie`."""
        return tuple(salama_core.response_parts(self)[1])

    @body.setter
    def body(self, value: bytes | str | None) -> None:
        self._body = value

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        """Send it as an ASGI app, for middleware that answers by itself: `await JSONResponse(...)(scope, receive, send)`."""
        from ._asgi import respond
        await respond(self, send)

    def set_cookie(self, key: str, value: str = "", max_age: int | None = None, expires: Any = None, path: str | None = "/",
                   domain: str | None = None, secure: bool = False, httponly: bool = False,
                   samesite: str | None = "lax", partitioned: bool = False) -> None:
        """Add a Set-Cookie header (same arguments as in FastAPI)."""
        import email.utils
        import http.cookies

        c: http.cookies.SimpleCookie = http.cookies.SimpleCookie()
        c[key] = value
        m = c[key]
        if max_age is not None:
            m["max-age"] = max_age
        if expires is not None:
            if isinstance(expires, datetime.datetime):
                expires = email.utils.format_datetime(expires.astimezone(datetime.timezone.utc), usegmt=True)
            elif isinstance(expires, int):
                expires = email.utils.formatdate(time.time() + expires, usegmt=True)
            m["expires"] = expires
        if path is not None:
            m["path"] = path
        if domain is not None:
            m["domain"] = domain
        if secure:
            m["secure"] = True
        if httponly:
            m["httponly"] = True
        if samesite is not None:
            if samesite.lower() not in ("lax", "strict", "none"):
                raise ValueError("samesite must be 'lax', 'strict' or 'none'")
            m["samesite"] = samesite
        # http.cookies knows Partitioned since Python 3.14
        self._cookies.append(c.output(header="").strip() + ("; Partitioned" if partitioned else ""))

    def delete_cookie(self, key: str, path: str = "/", domain: str | None = None, secure: bool = False,
                      httponly: bool = False, samesite: str | None = "lax", partitioned: bool = False) -> None:
        self.set_cookie(key, "", max_age=0, expires=0, path=path, domain=domain, secure=secure, httponly=httponly,
                        samesite=samesite, partitioned=partitioned)

    def __repr__(self) -> str:
        return f"<Response {self.status_code}>"


class JSONResponse(Response):
    def __init__(self, content: Any = None, status_code: int = 200, headers: dict | None = None,
                 media_type: str | None = None, body: bytes | str | None = None, background: Any = None):
        if isinstance(content, str) and body is None:  # a JSON string, not plain text
            body = _json.dumps(content, ensure_ascii=False).encode()
        super().__init__(content, status_code, headers, media_type or "application/json", body, background)


def _response_of(out: Any, status_code: int = 200) -> Response:
    """What a handler returned, as a response: a str is JSON, as in FastAPI."""
    return (JSONResponse if isinstance(out, str) else Response)(out, status_code=status_code)


class PlainTextResponse(Response):
    def __init__(self, content: str = "", status_code: int = 200, headers: dict | None = None,
                 media_type: str | None = None, background: Any = None):
        super().__init__(None, status_code, headers, media_type or "text/plain", content, background)


class HTMLResponse(Response):
    def __init__(self, content: str = "", status_code: int = 200, headers: dict | None = None,
                 media_type: str | None = None, background: Any = None):
        super().__init__(None, status_code, headers, media_type or "text/html", content, background)


class RedirectResponse(Response):
    def __init__(self, url: str, status_code: int = 307, headers: dict | None = None, background: Any = None):
        import urllib.parse

        super().__init__(body=b"", status_code=status_code, headers=headers, background=background)
        self.headers["location"] = urllib.parse.quote(str(url), safe=":/%#?=@[]!$&'()*+,;")


class FileResponse(Response):
    """A file as the response. It is read into memory: for a folder of files, or big ones, use
    `app.mount_static`, which streams them from Rust. `filename` makes browsers download it, or only names it with
    `content_disposition_type="inline"`."""

    def __init__(self, path: Any, status_code: int = 200, headers: dict | None = None, media_type: str | None = None,
                 filename: str | None = None, background: Any = None, content_disposition_type: str = "attachment"):
        import urllib.parse

        media_type = media_type or mimetypes.guess_type(str(filename or path))[0] or "application/octet-stream"
        super().__init__(body=_FsPath(path).read_bytes(), status_code=status_code, headers=headers, media_type=media_type,
                         background=background)
        self.path = path
        self.filename = filename
        if filename is not None:
            quoted = urllib.parse.quote(filename)
            name = f'filename="{filename}"' if quoted == filename else f"filename*=utf-8''{quoted}"
            self.headers.setdefault("content-disposition", f"{content_disposition_type}; {name}")

    @property
    def body(self) -> bytes:  # as in Starlette, where code tells files from other responses this way
        raise AttributeError("a FileResponse has no body; read its path")


class BackgroundTasks:
    """Work to do after the response, as in FastAPI: declare a parameter `tasks: BackgroundTasks`
    and call `tasks.add_task(fn, *args, **kwargs)`. Tasks run one after another once the handler has
    returned; they do not run when it raises. An error in one is logged."""

    def __init__(self) -> None:
        self.tasks: list[tuple] = []

    def add_task(self, func: Callable, *args: Any, **kwargs: Any) -> None:
        self.tasks.append((func, args, kwargs))

    async def __call__(self) -> None:
        for fn, args, kw in self.tasks:
            try:
                if inspect.iscoroutinefunction(fn):
                    await fn(*args, **kw)
                else:  # off the event loop: it may block
                    await asyncio.to_thread(fn, *args, **kw)
            except Exception:  # noqa: BLE001
                traceback.print_exc()

    def _start(self) -> None:
        if not self.tasks:
            return
        run = self if _WATCHED_TASKS is None else _watched(self)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # a `def` route, on a Rust thread
            t = threading.Thread(target=lambda: asyncio.run(run()), name="salama-background")
            t.start()  # not a daemon: the process waits for it before it exits
            return
        task = _keep(loop.create_task(run()))
        if not task.done():
            _BACKGROUND.add(task)
            task.add_done_callback(_BACKGROUND.discard)


class BackgroundTask(BackgroundTasks):
    """One function to run after the answer: `JSONResponse(data, background=BackgroundTask(send_mail, to))`."""

    def __init__(self, func: Callable, *args: Any, **kwargs: Any) -> None:
        super().__init__()
        self.add_task(func, *args, **kwargs)


async def _then(chunks: Any, background: Any):
    """A stream, then its background tasks (also when the client goes away)."""
    try:
        async for c in chunks:
            yield c
    finally:
        background._start()


def _then_sync(chunks: Any, background: Any):
    try:
        yield from chunks
    finally:
        background._start()


_BACKGROUND: set = set()  # running background tasks; shutdown waits for them
_WATCHED_TASKS: set | None = None  # with a TestClient: an Event for each that is not done, for the client to wait for


def _watched(tasks: BackgroundTasks) -> Callable:
    done = threading.Event()
    _WATCHED_TASKS.add(done)

    async def run() -> None:
        try:
            await tasks()
        finally:
            _WATCHED_TASKS.discard(done)
            done.set()
    return run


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
                 media_type: str = "text/plain; charset=utf-8", background: Any = None, *, buffer: int = 16,
                 timeout: float | None = None):
        if background is not None:  # when the stream has ended
            content = (_then if hasattr(content, "__aiter__") else _then_sync)(content, background)
        self.content = content
        self.status_code = status_code
        self.headers = Headers(headers)
        self.media_type = media_type  # Rust adds the charset of a text
        self.buffer = buffer
        self.timeout = timeout
        self._cookies: list[str] = []

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        """Send it as an ASGI app, as Response does."""
        from ._asgi import respond
        await respond(self, send)

    set_cookie, delete_cookie = Response.set_cookie, Response.delete_cookie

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
        stopping = False

        def client_gone() -> None:
            nonlocal stopping
            if not stopping:  # a second cancel would cut the generator's own cleanup short
                stopping = True
                task.cancel()

        sink.on_close(loop, client_gone)  # stop the generator where it waits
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
                    if batch:
                        try:
                            sent = await flush()
                        except asyncio.CancelledError:
                            sent = False
                        if not sent:
                            # The client left while the generator is in the middle of an await. Closing it
                            # there would skip its async cleanup (an upstream connection stays open):
                            # cancel it instead, so it gets CancelledError below, where it waits.
                            stopping = True
                            task.cancel()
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
        self._cookies: list[str] = []

    set_cookie, delete_cookie = Response.set_cookie, Response.delete_cookie


# ------------------------------------------------------------------ WebSockets

class WebSocketDisconnect(Exception):
    """The client closed the connection (or it was lost: code 1006)."""

    def __init__(self, code: int = 1000, reason: str = ""):
        super().__init__(f"WebSocket closed ({code}{': ' + reason if reason else ''})")
        self.code, self.reason = code, reason


class WebSocketException(Exception):
    """Raise it in a websocket handler or its dependencies to close the connection with `code`
    (before accept(): to refuse it, HTTP 403)."""

    def __init__(self, code: int, reason: str | None = None):
        super().__init__(f"{code}{': ' + reason if reason else ''}")
        self.code, self.reason = code, reason or ""


class NoMatchFound(Exception):
    """url_for() / url_path_for(): no route has this name and these path parameters."""


# for salama.testclient: Sec-WebSocket-Key -> what happened to that connection
_WS_WATCH: dict[str, Any] = {}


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

    # as in Request
    app = property(lambda self: self._req.app)
    url = property(lambda self: self._req.url)
    base_url = property(lambda self: self._req.base_url)
    client = property(lambda self: self._req.client)
    state = property(lambda self: self._req.state)
    scope = property(lambda self: self._req.scope)  # the ASGI scope
    user = property(lambda self: self._req.user)
    auth = property(lambda self: self._req.auth)
    session = property(lambda self: self._req.session)  # to read: a WebSocket cannot set cookies
    cookies = property(lambda self: self._req.cookies)

    def url_for(self, name: str, /, **path_params: Any) -> URL:
        return self._req.url_for(name, **path_params)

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
        if _WS_WATCH and (w := _WS_WATCH.get(self.headers.get("sec-websocket-key", ""))) is not None:
            w.closed = (code, reason)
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


def _add_body(e: Exception, request: Any) -> None:
    """`exc.body` for exception handlers: what was sent, if something in it is wrong."""
    if isinstance(e, RequestValidationError) and e.body is None and any(list(x["loc"][:1]) == ["body"] for x in e.errors()):
        try:
            e.body = request.json()
        except ValueError:
            ctype = request.headers.get("content-type", "").lower()
            e.body = request.form() if "form" in ctype else request.body


class RequestValidationError(Exception):
    """The request does not match the handler's parameters (answered with 422). `errors()` lists
    what is wrong. Register `@app.exception_handler(RequestValidationError)` to answer differently."""

    def __init__(self, errors: list, body: Any = None):
        super().__init__(errors)
        self._errors = errors
        self.body = body

    def errors(self) -> list:
        return self._errors

    def _salama_as_response(self) -> "Response":  # called from Rust
        return JSONResponse({"detail": self._errors}, status_code=422)


def _pydantic_errors(e: Exception, loc: tuple) -> list:
    out = []
    for err in e.errors(include_url=False):
        if "ctx" in err:  # may hold the ValueError a validator raised
            err["ctx"] = {k: str(v) if isinstance(v, BaseException) else v for k, v in err["ctx"].items()}
        err["loc"] = [*loc, *err["loc"]]
        err.pop("input", None) if isinstance(err.get("input"), (dict, list)) else None
        out.append(err)
        if len(out) == 100:
            break
    return out


_SUPPORTED_TYPES = ("int, float, str, bool, list[...], dict, Any, X | None, "
                    "a Pydantic model / dataclass / TypedDict, or another type pydantic can validate")

_VALIDATION_ERROR = {
    "title": "ValidationError", "type": "object", "required": ["loc", "msg", "type"],
    "properties": {"loc": {"title": "Location", "type": "array", "items": {"anyOf": [{"type": "string"}, {"type": "integer"}]}},
                   "msg": {"title": "Message", "type": "string"}, "type": {"title": "Error Type", "type": "string"},
                   "input": {"title": "Input"}, "ctx": {"title": "Context", "type": "object"}}}
_HTTP_VALIDATION_ERROR = {
    "title": "HTTPValidationError", "type": "object",
    "properties": {"detail": {"title": "Detail", "type": "array", "items": {"$ref": "#/components/schemas/ValidationError"}}}}

_DOCS_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>{title} - docs</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css"></head>
<body><div id="swagger-ui"></div>
<script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
<script>SwaggerUIBundle({{url: {url}, dom_id: "#swagger-ui", oauth2RedirectUrl: location.origin + {redirect}, ...{more}}});</script>
</body></html>"""

# where a login server sends the browser back to, in the window that Swagger UI opened
_DOCS_REDIRECT_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>Signing in</title></head><body><script>
const o = window.opener && window.opener.swaggerUIRedirectOauth2;
if (o) {
  const q = Object.fromEntries(new URLSearchParams(location.hash.length > 1 ? location.hash.slice(1) : location.search));
  const fail = message => o.errCb({authId: o.auth.name, source: "auth", level: "error", message});
  if (q.state !== o.state) fail("The login server sent back another state; try again.");
  else if (q.error) fail(q.error + (q.error_description ? ": " + q.error_description : ""));
  else if (q.code) {
    delete o.state;
    o.auth.code = q.code;
    o.callback({auth: o.auth, redirectUrl: o.redirectUrl});
  } else if (q.access_token) o.callback({auth: o.auth, token: q, isValid: true, redirectUrl: o.redirectUrl});
  else fail("The login server sent no code.");
  window.close();
}
</script></body></html>"""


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
_HOST_HEADER = re.compile(r"(?:[A-Za-z0-9._~%!$&'()*+,;=-]+|\[[0-9A-Fa-f:.]+\])(?::(\d{1,5}))?")
_LIFESPANS: dict = {}  # event loop -> entered lifespan context
_LOOP_THREADS: dict = {}  # event loop -> its thread, which closes it
_PATH_PARAM = re.compile(r"{([A-Za-z_][A-Za-z0-9_]*)(?::path)?}")
_REST_PARAM = re.compile(r"{([A-Za-z_][A-Za-z0-9_]*):path}")  # `{name:path}`: the rest of the path, with its slashes


_CONSTRAINTS = ("ge", "gt", "le", "lt", "min_length", "max_length")


class _Marker:
    source = ""

    def __init__(self, default: Any = inspect.Parameter.empty, *, default_factory: Callable | None = None,
                 alias: str | None = None, title: str | None = None, description: str | None = None,
                 ge: float | None = None, gt: float | None = None, le: float | None = None, lt: float | None = None,
                 min_length: int | None = None, max_length: int | None = None, pattern: str | None = None,
                 multiple_of: float | None = None, examples: list | None = None, deprecated: bool | None = None,
                 include_in_schema: bool = True, json_schema_extra: dict | None = None):
        # Query(...) / Path(...) mean "required", as in FastAPI
        self.default = inspect.Parameter.empty if default is ... else default
        self.default_factory = default_factory
        self.alias, self.title, self.description = alias, title, description
        self.ge, self.gt, self.le, self.lt = ge, gt, le, lt
        self.min_length, self.max_length = min_length, max_length
        self.pattern, self.multiple_of = pattern, multiple_of
        self.examples, self.deprecated, self.include_in_schema = examples, deprecated, include_in_schema
        self.json_schema_extra = json_schema_extra


class Path(_Marker):
    source = "path"


class Query(_Marker):
    source = "query"


class Header(_Marker):
    source = "header"


class Cookie(_Marker):
    source = "cookie"


class Body(_Marker):
    """A value from the JSON body. `embed=True`: expect it under its name, `{"item": ...}`."""
    source = "body"

    def __init__(self, default: Any = inspect.Parameter.empty, *, embed: bool = False, **kw: Any):
        super().__init__(default, **kw)
        self.embed = embed


class Form(_Marker):
    """A field of an HTML form (urlencoded or multipart). On a model: its fields are the form's."""
    source = "form"

    def __init__(self, default: Any = inspect.Parameter.empty, *, media_type: str | None = None, **kw: Any):
        super().__init__(default, **kw)
        self.media_type = media_type


class File(Form):
    """An uploaded file, for a parameter of type `bytes` or `UploadFile`."""


class UploadFile:
    """An uploaded file: `filename`, `content_type`, `size`, `headers`, and its content through
    `await file.read()` or, in a `def` handler, `file.file` (an ordinary binary file object).

    The content is in memory (request bodies are limited by `Salama(max_body_bytes=...)`).
    `filename` is what the client sent: do not use it as a path as it is."""

    def __init__(self, file: Any, *, size: int | None = None, filename: str | None = None, headers: Any = None):
        self.file = file
        self.size = size
        self.filename = filename
        self.headers = {str(k).lower(): v for k, v in dict(headers or {}).items()}

    @classmethod
    def _part(cls, filename: str, content_type: str | None, headers: dict, data: bytes) -> "UploadFile":
        """Called from Rust."""
        self = cls.__new__(cls)
        self.file, self.size, self.filename, self.headers = io.BytesIO(data), len(data), filename, headers
        return self

    @property
    def content_type(self) -> str | None:
        return self.headers.get("content-type")

    async def read(self, size: int = -1) -> bytes:
        return self.file.read(size)

    async def write(self, data: bytes) -> None:
        if self.size is not None:
            self.size += len(data)
        self.file.write(data)

    async def seek(self, offset: int) -> None:
        self.file.seek(offset)

    async def close(self) -> None:
        self.file.close()

    def __repr__(self) -> str:
        return f"UploadFile(filename={self.filename!r}, size={self.size}, content_type={self.content_type!r})"

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:  # as a field of a form model
        from pydantic_core import core_schema
        return core_schema.is_instance_schema(cls)

    @classmethod
    def __get_pydantic_json_schema__(cls, schema: Any, handler: Any) -> dict:
        return dict(_BINARY)


_BINARY = {"type": "string", "format": "binary"}  # Swagger UI shows a file picker


class FormData(dict):
    """`request.form()`: {name: str or UploadFile}, the last value of each name; `getlist(name)` has
    them all and `multi_items()` every pair. (`await request.form()`, as in FastAPI, works too.)"""

    def __init__(self, items: list):
        super().__init__(items)
        self._items = [tuple(i) for i in items]

    def getlist(self, name: str) -> list:
        return [v for k, v in self._items if k == name]

    def multi_items(self) -> list:
        return list(self._items)

    async def close(self) -> None:
        pass

    def __await__(self):
        return self
        yield  # makes this a generator that ends at once

    async def __aenter__(self) -> "FormData":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        pass


class Depends:
    """`Depends(fn)`; `Depends()` uses the parameter's type, e.g. `page: Page = Depends()`."""

    def __init__(self, dependency: Callable | None = None, *, use_cache: bool = True):
        self.dependency = dependency
        self.use_cache = use_cache


class Security(Depends):
    """`Depends` that also names the OAuth2 scopes a route needs: `Security(current_user, scopes=["items"])`.
    `current_user` gets them in a `SecurityScopes` parameter and does the check."""

    def __init__(self, dependency: Callable | None = None, *, scopes: Any = None, use_cache: bool = True):
        super().__init__(dependency, use_cache=use_cache)
        if isinstance(scopes, str):
            raise SalamaError(f"Security(): scopes= takes a list, got {scopes!r}; write scopes=[{scopes!r}]")
        self.scopes = list(scopes or [])


class SecurityScopes:
    """A parameter of this type gets the scopes of every Security() on the way to this dependency."""

    def __init__(self, scopes: list[str] | None = None):
        self.scopes = list(scopes or [])
        self.scope_str = " ".join(self.scopes)


class _SecurityBase:
    """The base of the classes in salama.security: dependencies that are shown in /docs.
    `model`: the scheme as in OpenAPI, `scheme_name`: its name there."""
    model: dict
    scheme_name: str

    def _check(self, salama_request_: Request) -> Any:  # a name that no handler parameter has
        raise NotImplementedError

    async def __call__(self, request: Request) -> Any:
        """For subclasses (`await super().__call__(request)`). Salama itself calls _check, which is not
        async, so a `def` handler stays on its thread."""
        return self._check(request)


# asyncio keeps only weak references to tasks: a handler waiting on something only it refers to
# would be destroyed by the garbage collector ("Task was destroyed but it is pending!"), and
# its client would get a 500. Every task salama starts is kept here until it is done.
_RUNNING: set = set()


def _keep(task):
    if not task.done():
        _RUNNING.add(task)
        task.add_done_callback(_RUNNING.discard)
    return task


def _start_task(loop: asyncio.AbstractEventLoop, coro, responder) -> None:
    """Called by Rust on the loop's own thread: run `coro`, then call `responder(task)`."""
    task = loop.create_task(coro)
    if task.done():  # finished eagerly: answer now, without another turn of the loop
        responder(task)
        return
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)
    task.add_done_callback(responder)


_QUEUES: dict = {}  # event loop -> its salama_core.LoopQueue: requests that Rust hands to it
_STOPPING = threading.Event()  # set once shutdown starts: a second Ctrl+C must not cut the hooks short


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

    def __init__(self, fn: Callable, args: dict[str, str], deps: dict[str, "_Dep"], use_cache: bool = True):
        self.use_cache = use_cache
        if not (inspect.isroutine(fn) or inspect.isclass(fn) or isinstance(fn, functools.partial)):
            fn = fn.__call__  # an object that can be called: look at its method
        self.fn = self.key = fn  # key: which calls share one result in a request
        self.args = args  # its plain (request) params: {name: name in the plan}
        self.deps = deps  # param name -> sub-dependency
        self.is_gen = inspect.isgeneratorfunction(fn)
        self.is_agen = inspect.isasyncgenfunction(fn)
        self.is_async = inspect.iscoroutinefunction(fn) or self.is_agen


def _unwrap_optional(tp: Any) -> tuple[Any, bool]:
    """Return (inner type, is_optional) for `X | None` / Optional[X] (Annotated is looked through)."""
    if typing.get_origin(tp) is typing.Annotated:
        tp = typing.get_args(tp)[0]
    origin = typing.get_origin(tp)
    if origin in (typing.Union, _types.UnionType):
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


class _NeedsPydantic(TypeError):
    """Rust cannot check this type completely: pydantic does it, in Python."""


# What Rust checks itself (annotated_types objects). Any other metadata (pattern, validators...)
# means the value goes through pydantic: a rule must never be skipped silently.
_RUST_CHECKS = {"Ge", "Gt", "Le", "Lt", "MinLen", "MaxLen"}
# model_config keys that do not change how input is validated
_HARMLESS_CONFIG = {"title", "json_schema_extra", "from_attributes", "protected_namespaces", "use_attribute_docstrings",
                    "json_schema_serialization_defaults_required", "ser_json_timedelta", "ser_json_bytes", "frozen"}


def _constraints(meta: Any) -> dict:
    """ge/gt/le/lt/min_length/max_length from Field(...), Query(...), annotated_types objects."""
    out: dict = {}
    for m in meta:
        if isinstance(m, (str, Depends)):
            continue
        if isinstance(m, _Marker):
            if m.pattern is not None or m.multiple_of is not None:
                raise _NeedsPydantic("pattern / multiple_of")
        elif hasattr(m, "metadata") and isinstance(getattr(m, "metadata"), list):  # pydantic FieldInfo
            out.update(_constraints(m.metadata))
            continue
        elif type(m).__name__ not in _RUST_CHECKS:
            raise _NeedsPydantic(type(m).__name__)
        for name in _CONSTRAINTS:
            v = getattr(m, name, None)
            if v is not None and not callable(v):
                if not isinstance(v, (int, float)):  # e.g. a limit on a date
                    raise _NeedsPydantic(f"{name}={v!r}")
                out[name] = v
    return out


def _constrain(kind: Any, cons: dict) -> Any:
    return ("constrained", kind, cons) if cons else kind


def _check_plain_model(tp: Any) -> None:
    """Raise _NeedsPydantic when a pydantic model has rules beyond its field types and limits."""
    d = getattr(tp, "__pydantic_decorators__", None)
    if d is not None and (d.field_validators or d.model_validators or d.validators or d.root_validators):
        raise _NeedsPydantic(f"{tp.__name__} has validators")
    if set(getattr(tp, "model_config", None) or ()) - _HARMLESS_CONFIG:
        raise _NeedsPydantic(f"{tp.__name__} has a model_config")
    if getattr(tp, "__pydantic_root_model__", False):
        raise _NeedsPydantic(f"{tp.__name__} is a RootModel")
    for f in tp.model_fields.values():
        if f.alias is not None or f.validation_alias is not None or f.discriminator is not None:
            raise _NeedsPydantic(f"{tp.__name__} has aliases")


def _model_fields(tp: Any) -> list[tuple[str, Any, bool]]:
    if hasattr(tp, "model_fields"):
        _check_plain_model(tp)
        # pydantic keeps Field(ge=...) constraints in metadata: re-attach them as Annotated
        return [(n, typing.Annotated[(f.annotation, *f.metadata)] if f.metadata else f.annotation, f.is_required())
                for n, f in tp.model_fields.items()]
    hints = typing.get_type_hints(tp, include_extras=True)
    if typing.is_typeddict(tp):
        req = tp.__required_keys__
        return [(n, t, n in req) for n, t in hints.items()]
    out = []
    for f in dataclasses.fields(tp):
        if not f.init:
            continue
        has_default = f.default is not dataclasses.MISSING or f.default_factory is not dataclasses.MISSING
        out.append((f.name, hints[f.name], not has_default))
    return out


def _kind(tp: Any, _inside: tuple = ()) -> Any:
    """Translate a Python type hint into the kind spec the Rust core understands.
    Raises _NeedsPydantic (a TypeError) for what Rust cannot check."""
    if typing.get_origin(tp) is typing.Annotated:
        base, *meta = typing.get_args(tp)
        return _constrain(_kind(base, _inside), _constraints(meta))
    tp, optional = _unwrap_optional(tp)
    if optional:
        return ("optional", _kind(tp, _inside))
    if tp in _SCALARS:
        return _SCALARS[tp]
    if tp is datetime.datetime:
        return ("iso", "datetime", datetime.datetime.fromisoformat)
    if tp is datetime.date:
        return ("iso", "date", datetime.date.fromisoformat)
    if isinstance(tp, type) and issubclass(tp, enum.Enum):
        values = [m.value for m in tp]
        if not all(isinstance(v, (str, int)) for v in values):
            raise _NeedsPydantic(f"unsupported: {tp.__name__} (Enum values must be str or int)")
        return ("choice", values, tp)
    if typing.get_origin(tp) is typing.Literal:
        return ("choice", list(typing.get_args(tp)), None)
    if tp is Any or tp is object:
        return "any"
    origin = typing.get_origin(tp)
    if tp is list or origin is list:
        args = typing.get_args(tp)
        return ("list", _kind(args[0], _inside) if args else "any")
    if tp is dict or origin is dict:
        args = typing.get_args(tp)
        if args and not (args[0] is str and args[1] in (Any, object)):
            raise _NeedsPydantic(_type_name(tp))
        return "dict"
    if _is_model(tp):
        if tp in _inside:
            raise _NeedsPydantic(f"{tp.__name__} contains itself")
        fields = [(name, _kind(ftp, (*_inside, tp)), required) for name, ftp, required in _model_fields(tp)]
        if typing.is_typeddict(tp):
            factory = None
        elif hasattr(tp, "model_construct"):
            factory = tp.model_construct  # already validated in Rust: skip pydantic validation
        else:
            factory = tp
        parser = None
        validator = getattr(tp, "__pydantic_validator__", None)
        if validator is not None:
            validate = validator.validate_json

            def parser(raw: bytes) -> Any:
                return validate(raw, strict=True)
        return ("model", fields, factory, parser)
    raise _NeedsPydantic(f"unsupported: {_type_name(tp)}")


_MISSING = type("_Missing", (), {"__repr__": lambda self: "<missing>"})()


def _is_sequence(tp: Any) -> bool:
    tp = _unwrap_optional(tp)[0]
    return (typing.get_origin(tp) or tp) in (list, set, frozenset, tuple)


def _pydantic_kind(tp: Any, marker: "_Marker | None", source: str) -> Any:
    """("pydantic", TypeAdapter, what Rust passes on): for types and rules only pydantic knows."""
    try:
        import pydantic
    except ImportError:
        raise TypeError("needs pydantic: pip install pydantic") from None
    if typing.get_origin(tp) is typing.Annotated:  # salama's own markers mean nothing to pydantic
        base, *meta = typing.get_args(tp)
        meta = [m for m in meta if not isinstance(m, (_Marker, Depends))]
        tp = typing.Annotated[(base, *meta)] if meta else base
    if marker is not None:
        rules = {k: v for k in (*_CONSTRAINTS, "pattern", "multiple_of") if (v := getattr(marker, k)) is not None}
        if rules:
            inner, optional = _unwrap_optional(tp)
            tp = typing.Annotated[inner, pydantic.Field(**rules)]
            if optional:
                tp = tp | None
    try:
        adapter = pydantic.TypeAdapter(tp)
    except pydantic.errors.PydanticUserError as e:
        raise TypeError(str(e).splitlines()[0]) from None
    raw: Any = ("form_any", UploadFile._part) if source == "form" else "any"
    if source in ("query", "form") and _is_sequence(tp):
        raw = ("list", raw)
    return ("pydantic", adapter, raw)


def _file_type(tp: Any) -> Any:
    """UploadFile or bytes when `tp` is that, or a list of it, or either `| None`; else None."""
    tp = _unwrap_optional(tp)[0]
    if typing.get_origin(tp) is list:
        tp = typing.get_args(tp)[0]
    return tp if tp in (UploadFile, bytes) else None


def _form_kind(tp: Any, marker: "_Marker | None") -> Any:
    """The kind of a Form() / File() parameter. Raises _NeedsPydantic like _kind."""
    inner, optional = _unwrap_optional(tp)
    if _is_model(inner):
        _, adapter, _ = _pydantic_kind(tp, None, "form")
        return ("pydantic", _FormModel(adapter, inner, optional), ("form_all", UploadFile._part))
    file = _file_type(tp)
    if file is None:
        return _kind(tp)
    kind: Any = ("upload", UploadFile._part) if file is UploadFile else "bytes"
    if inner is not file:
        kind = ("list", kind)
    if optional:
        kind = ("optional", kind)
    if marker is not None and _constraints([marker]):
        return (*_pydantic_kind(tp, marker, "form")[:2], kind)
    return kind


class _FormModel:
    """Validates the fields of a form as one model (`data: Annotated[Login, Form()]`)."""

    def __init__(self, adapter: Any, model: Any, optional: bool):
        self.adapter, self.optional = adapter, optional
        fields = getattr(model, "model_fields", None)
        if fields is not None:
            self.hints = {(f.validation_alias if isinstance(f.validation_alias, str) else f.alias) or n: f.annotation
                          for n, f in fields.items()}
        else:
            self.hints = typing.get_type_hints(model)
        self.has_files = any(_file_type(t) is UploadFile for t in self.hints.values())

    def validate_python(self, items: list) -> Any:
        if self.optional and not items:
            return None
        data: dict = {}
        for name, value in items:
            if isinstance(value, UploadFile) and not value.filename and not value.size and name in self.hints:
                continue  # a file input where nothing was chosen
            if _is_sequence(self.hints.get(name)):
                data.setdefault(name, []).append(value)
            elif value == "" and name in self.hints:  # an empty input counts as not filled in
                data.pop(name, None)
            else:
                data[name] = value
        return self.adapter.validate_python(data)

    def json_schema(self, **kw: Any) -> dict:
        return self.adapter.json_schema(**kw)


class _ParamModel:
    """The query parameters, headers or cookies as one model (`filters: Annotated[Filters, Query()]`)."""

    def __init__(self, source: str, model: Any):
        from pydantic import TypeAdapter
        self.source, self.adapter = source, TypeAdapter(model)
        self.__name__ = getattr(model, "__name__", "model")
        fields = getattr(model, "model_fields", None)
        if fields is not None:
            self.fields = {(f.validation_alias if isinstance(f.validation_alias, str) else f.alias) or n: f.annotation
                           for n, f in fields.items()}
        else:
            self.fields = typing.get_type_hints(model)

    def wire(self, name: str) -> str:
        return name.replace("_", "-").lower() if self.source == "header" else name

    def __call__(self, __salama_request__: Any) -> Any:
        request = __salama_request__
        if self.source == "query":
            params = request.query_params
            data = {k: params.getlist(k) if _is_sequence(_unwrap_optional(self.fields.get(k, str))[0]) else v for k, v in params.items()}
        elif self.source == "cookie":
            data = dict(request.cookies)
        else:
            headers = request.headers
            data = {}
            for name, tp in self.fields.items():
                if (v := headers.get(self.wire(name))) is not None:
                    data[name] = [x.strip() for x in v.split(",")] if _is_sequence(_unwrap_optional(tp)[0]) else v
        try:
            return self.adapter.validate_python(data)
        except ValueError as e:
            if not hasattr(e, "errors"):
                raise
            raise RequestValidationError(_pydantic_errors(e, (self.source,))) from None

    def openapi(self, components: dict) -> list[dict]:
        schema = _adapter_schema(self.adapter, components)
        if "$ref" in schema:
            schema = components.get(schema["$ref"].rsplit("/", 1)[1], {})
        needed = schema.get("required", ())
        return [{"name": self.wire(n), "in": self.source, "required": n in needed, "schema": p,
                 **({"description": p["description"]} if "description" in p else {})}
                for n, p in schema.get("properties", {}).items()]


def _rust_kind(kind: Any) -> Any:
    return kind[2] if kind[0] == "pydantic" else kind


def _holds_model(tp: Any) -> bool:
    """Is `tp` (a return annotation) a model, or a list / dict / union with one in it?"""
    if _is_model(tp) and isinstance(tp, type):
        return True
    return any(_holds_model(a) for a in typing.get_args(tp))


def _holds_response(tp: Any) -> bool:
    if isinstance(tp, type) and typing.get_origin(tp) is None:
        return issubclass(tp, (Response, StreamingResponse, ProxyStream))
    return any(_holds_response(a) for a in typing.get_args(tp))


def _needs_dump(tp: type) -> bool:
    """Called from Rust, once per class it encodes: True for a pydantic model whose JSON is not
    just its fields as they are (aliases, computed fields, serializers, excluded or extra fields)."""
    fields = getattr(tp, "model_fields", None)
    d = getattr(tp, "__pydantic_decorators__", None)
    if d is None or fields is None:
        return tp.__module__.startswith("pydantic")  # HttpUrl, SecretStr...: _encode makes them text
    cfg = getattr(tp, "model_config", None) or {}
    return bool(d.computed_fields or d.field_serializers or d.model_serializers or cfg.get("extra") == "allow"
                or cfg.get("alias_generator") or cfg.get("json_encoders") or getattr(tp, "__pydantic_root_model__", False)
                or any(f.serialization_alias or f.alias or f.exclude or f.metadata and any(
                    "Serializer" in type(m).__name__ for m in f.metadata) for f in fields.values()))


def _encode(obj: Any) -> Any:
    """Called from Rust for a value it has no JSON form for."""
    import decimal
    import uuid

    if hasattr(obj, "model_dump") and hasattr(type(obj), "model_fields"):
        return obj.model_dump(mode="json", by_alias=True)
    if isinstance(obj, (set, frozenset, collections.deque)):
        return list(obj)
    if isinstance(obj, decimal.Decimal):  # as FastAPI: a whole number stays whole
        if not obj.is_finite():
            return None
        return int(obj) if obj.as_tuple().exponent >= 0 else float(obj)
    if isinstance(obj, (uuid.UUID, _FsPath)):
        return str(obj)
    if isinstance(obj, datetime.timedelta):
        return obj.total_seconds()
    if isinstance(obj, bytes):
        return obj.decode()
    if type(obj).__module__.startswith("pydantic"):  # HttpUrl, SecretStr...
        return str(obj)
    if isinstance(obj, collections.abc.Mapping):
        return dict(obj)
    if hasattr(obj, "__iter__") and not isinstance(obj, type):
        return list(obj)
    raise TypeError(f"cannot encode {type(obj).__name__} as JSON; return a dict, list, str, number, a model, "
                    f"or convert it first")


def _hints(fn: Any) -> dict:
    """Type hints of a function's parameters; also for a class or an object with __call__."""
    while isinstance(fn, functools.partial):
        fn = fn.func
    if inspect.isclass(fn):
        out = typing.get_type_hints(fn, include_extras=True)
        if "__init__" in vars(fn) or not out:
            out.update(typing.get_type_hints(fn.__init__, include_extras=True))
        return out
    if not inspect.isroutine(fn) and not hasattr(fn, "__wrapped__"):
        fn = type(fn).__call__
    return typing.get_type_hints(fn, include_extras=True)


def _drive(out: Any) -> Any:
    """The result of `out`, which may be a coroutine, from code without an event loop."""
    if not inspect.isawaitable(out):
        return out
    try:
        out.send(None)
    except StopIteration as e:  # finished without waiting: the usual case for error handlers
        return e.value
    out.close()
    raise RuntimeError("an exception handler of a `def` route waited for something (await): "
                       "make the route `async def`, or the handler `def`")


def _type_name(tp: Any) -> str:
    return tp.__name__ if isinstance(tp, type) and not typing.get_args(tp) else repr(tp).replace("typing.", "")


_OPENAPI_CONSTRAINTS = {"ge": "minimum", "gt": "exclusiveMinimum", "le": "maximum", "lt": "exclusiveMaximum"}


def _adapter_schema(adapter: Any, components: dict, mode: str = "validation") -> dict:
    """pydantic's JSON schema; the models in it go to `components`."""
    try:
        schema = adapter.json_schema(ref_template="#/components/schemas/{model}", mode=mode)
    except Exception:  # noqa: BLE001  a type without a JSON schema must not break /docs
        return {}
    components.update(schema.pop("$defs", {}))
    if schema.get("type") == "object" and schema.get("title") and "properties" in schema:
        name = re.sub(r"[^A-Za-z0-9._-]", "_", schema["title"])
        if components.setdefault(name, schema) == schema:
            return {"$ref": f"#/components/schemas/{name}"}
    return schema


def _openapi_schema(kind: Any) -> dict:
    if kind == "bytes" or kind[0] == "upload":
        return dict(_BINARY)
    if kind[0] == "optional" and (kind[1] == "bytes" or kind[1][0] == "upload"):
        return dict(_BINARY)  # with "or null" Swagger UI shows no file picker; it is just not required
    if isinstance(kind, str):
        return {"int": {"type": "integer"}, "float": {"type": "number"}, "str": {"type": "string"},
                "bool": {"type": "boolean"}, "any": {}, "dict": {"type": "object"}}[kind]
    if kind[0] == "optional":
        return {"anyOf": [_openapi_schema(kind[1]), {"type": "null"}]}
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


def _path_by_name(names: list, name: str, path_params: dict) -> tuple:
    """(the URLPath of the route `name`, or None; the parameters of the routes with that name that did not fit)."""
    wanted = []
    for route, path, protocol in names:
        if route != name:
            continue
        params = _PATH_PARAM.findall(path)
        if set(params) != path_params.keys():
            wanted.append(f"({', '.join(params)})")
            continue
        rest = set(_REST_PARAM.findall(path))

        def fill(m: re.Match) -> str:
            value = str(path_params[m[1]])
            if m[1] in rest:
                return _quote(value.lstrip("/"), safe="/~!$&'()*+,;=:@")
            if not value:
                raise ValueError(f"url for {name!r}: {m[1]} is empty, and no route matches an empty part")
            return _quote(value, safe="~!$&'()*+,;=:@")
        return URLPath(_PATH_PARAM.sub(fill, path), protocol), wanted
    return None, wanted


def _embedded(bodies: list) -> bool:
    """Is each body parameter a key of the JSON body? As in FastAPI, by their names in the functions, not the aliases
    (a second `item`, of a dependency, is `item:2` in the plan)."""
    return len({p[0].split(":")[0] for p in bodies}) > 1 or any(p[6] for p in bodies)


def _static_files() -> type:
    from .staticfiles import StaticFiles
    return StaticFiles


def _join_path(*parts: str) -> str:
    out = "".join(p.rstrip("/") if i < len(parts) - 1 else p for i, p in enumerate(parts) if p)
    return out if out.startswith("/") else "/" + out


def _wrap_output(fn: Callable, with_deps: Callable, adapter: Any, meta: dict, name: str, response_param: str | None,
                 tasks_param: str | None) -> tuple[Callable, bool]:
    """(handler, is it async). `with_deps(finish)` puts the dependencies around `fn`; `finish` runs before they are
    closed, because a response_model may still read from them (SQLAlchemy loads relationships when they are used).

    What happens to a handler's result: response_model (validate + keep only its fields, via
    pydantic), response_class, the success status, the headers set on a `Response` parameter, and
    then the background tasks."""
    status_code = meta["status_code"]
    response_class = meta["response_class"]
    force_json = response_class is not None and issubclass(response_class, JSONResponse)
    if force_json:
        response_class = None  # JSON is what happens anyway
    dump = {"mode": "json", "by_alias": meta["by_alias"], **{k: True for k in meta["exclude"]}, **meta["fields"]}
    # a plain JSON answer: pydantic writes the text itself (middleware sees it as RawJSON)
    straight = status_code == 200 and response_class is None and response_param is None and not force_json
    dump_json = {k: v for k, v in dump.items() if k != "mode"}

    def finish(out: Any, values: dict) -> Any:
        resp = values[response_param] if response_param is not None else None
        if not isinstance(out, (Response, StreamingResponse, ProxyStream)):
            if adapter is not None:
                try:
                    out = adapter.validate_python(out, from_attributes=True)
                    if straight:
                        return RawJSON(adapter.dump_json(out, **dump_json))
                    out = adapter.dump_python(out, **dump)
                except ValueError as e:
                    raise RuntimeError(f"{name}() returned something that does not match its response_model "
                                       f"(or `->` annotation): {e}") from None
            code = (resp.status_code if resp is not None else None) or status_code
            if response_class is not None:
                out = response_class(out, status_code=code)
            elif code != 200 or resp is not None:
                out = _response_of(out, code)
            if resp is not None:
                out.headers.update(resp.headers)
                out._cookies.extend(resp._cookies)
        return out

    handler, is_async = with_deps(finish)
    if response_param is None and tasks_param is None:
        return handler, is_async

    def inject(values: dict) -> Any:
        if response_param is not None:
            values[response_param] = Response(status_code=None)
        if tasks_param is not None:
            values[tasks_param] = BackgroundTasks()
            return values[tasks_param]
        return None

    if is_async:
        async def wrapped(**values):
            tasks = inject(values)
            out = await handler(**values)
            if tasks is not None:
                tasks._start()
            return out
    else:
        def wrapped(**values):
            tasks = inject(values)
            out = handler(**values)
            if tasks is not None:
                tasks._start()
            return out
    return wrapped, is_async


class _Invalid:
    """In place of an argument that did not pass its checks."""

    def __repr__(self) -> str:
        return "<invalid>"


_INVALID = _Invalid()


def _convert(values: dict, checks: list) -> list:
    """Run pydantic on the parameters Rust could not check; the errors. checks: (name, adapter or None,
    location for errors, default, default_factory)."""
    errors: list = []
    for name, adapter, loc, default, factory in checks:
        v = values[name]
        if v is _INVALID:
            continue
        if v is _MISSING:
            values[name] = factory() if factory is not None else default
        elif adapter is not None:
            try:
                values[name] = adapter.validate_python(v)
            except ValueError as e:
                if not hasattr(e, "errors"):
                    raise
                errors += _pydantic_errors(e, loc)
                values[name] = _INVALID
    return errors


def _same_param(a: tuple, b: tuple) -> bool:
    """Are two parameters of one name, as (type, default), declared in the same way?"""
    def same(x: Any, y: Any) -> bool:
        if x is y:
            return True
        if type(x) is not type(y):
            return False
        if isinstance(x, _Marker):
            return all(same(v, vars(y).get(k)) for k, v in vars(x).items())
        if typing.get_origin(x) is typing.Annotated:
            return x.__origin__ == y.__origin__ and len(x.__metadata__) == len(y.__metadata__) and all(
                map(same, x.__metadata__, y.__metadata__))
        try:
            return bool(x == y)
        except Exception:  # noqa: BLE001  a default that cannot be compared
            return False
    return same(a[0], b[0]) and same(a[1], b[1])


def _guard(deps: dict, info: dict) -> tuple[Callable, bool]:
    """(run(values), is it async): the dependencies of a route whose input is wrong. As in FastAPI they still run,
    except those that need what is wrong, so without a login the answer is 401 and not what is wrong."""
    def any_async(ds: dict) -> bool:
        return any(d.is_async or any_async(d.deps) for d in ds.values())

    def inject(values: dict) -> None:
        if info["response"] is not None:
            values[info["response"]] = Response(status_code=None)
        if info["tasks"] is not None:
            values[info["tasks"]] = BackgroundTasks()

    def arguments(d: _Dep, values: dict, subs: dict) -> dict | None:
        kw = {**{n: values[k] for n, k in d.args.items()}, **subs}
        return None if any(v is _INVALID for v in kw.values()) else kw

    if any_async(deps):
        async def aresolve(d: _Dep, values: dict, cache: dict, cleanup: list) -> Any:
            if d.use_cache and d.key in cache:
                return cache[d.key]
            kw = arguments(d, values, {n: await aresolve(sub, values, cache, cleanup) for n, sub in d.deps.items()})
            if kw is None:
                out = _INVALID
            elif d.is_agen:
                gen = d.fn(**kw)
                out = await gen.__anext__()
                cleanup.append(gen)
            elif d.is_gen:
                gen = d.fn(**kw)
                out = next(gen)
                cleanup.append(gen)
            else:
                out = d.fn(**kw)
                if d.is_async:
                    out = await out
            cache[d.key] = out
            return out

        async def arun(values: dict, converted: bool = False) -> None:
            inject(values)
            cache: dict = {}
            cleanup: list = []
            exc = None
            try:
                if not converted:
                    _convert(values, info["checks"])
                for d in deps.values():
                    await aresolve(d, values, cache, cleanup)
            except BaseException as e:
                exc = e
                raise
            finally:
                await _afinish_deps(cleanup, exc)
        return arun, True

    def resolve(d: _Dep, values: dict, cache: dict, cleanup: list) -> Any:
        if d.use_cache and d.key in cache:
            return cache[d.key]
        kw = arguments(d, values, {n: resolve(sub, values, cache, cleanup) for n, sub in d.deps.items()})
        if kw is None:
            out = _INVALID
        elif d.is_gen:
            gen = d.fn(**kw)
            out = next(gen)
            cleanup.append(gen)
        else:
            out = d.fn(**kw)
        cache[d.key] = out
        return out

    def run(values: dict, converted: bool = False) -> None:
        inject(values)
        cache: dict = {}
        cleanup: list = []
        exc = None
        try:
            if not converted:
                _convert(values, info["checks"])
            for d in deps.values():
                resolve(d, values, cache, cleanup)
        except BaseException as e:
            exc = e
            raise
        finally:
            _finish_deps(cleanup, exc)
    return run, False


def _wrap_input(handler: Callable, is_async: bool, checks: list, guard: tuple | None = None) -> Callable:
    """Check what Rust could not (see _convert) before the handler; with errors, only the dependencies run."""
    if is_async:
        async def checked(**values):
            if errors := _convert(values, checks):
                if guard is not None:
                    out = guard[0](values, True)
                    if guard[1]:
                        await out
                raise RequestValidationError(errors)
            return await handler(**values)
    else:
        def checked(**values):
            if errors := _convert(values, checks):
                if guard is not None:
                    guard[0](values, True)
                raise RequestValidationError(errors)
            return handler(**values)
    return checked


def _with_request(plan: list) -> tuple[list, str, bool]:
    """(plan, the name of its request parameter, was it added: then the handler must not get it)"""
    name = next((n for n, src, *_ in plan if src == "request"), None)
    if name is not None:
        return plan, name, False
    return plan + [(_REQ, "request", "any", False, None)], _REQ, True


def _customized(custom: Callable, run_custom: Callable, handler: Callable, is_async: bool, plan: list) -> tuple:
    """(handler, True, plan) of a route whose route_class has its own get_route_handler()."""
    plan, req_name, hidden = _with_request(plan)

    async def wrapped(**values):
        request = values.pop(req_name) if hidden else values[req_name]
        if is_async:
            return await run_custom(custom, request, lambda: handler(**values))
        return await run_custom(custom, request, lambda: asyncio.to_thread(handler, **values))
    return wrapped, True, plan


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


class _RouteMethods:
    """@x.get / post / put / patch / delete / options / head / api_route, on top of `route()`."""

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

    def options(self, path: str, **kw):
        return self.route("OPTIONS", path, **kw)

    def head(self, path: str, **kw):
        return self.route("HEAD", path, **kw)

    def api_route(self, path: str, *, methods: list[str] = ("GET",), **kw):
        def decorator(fn: Callable) -> Callable:
            for m in methods:
                self.route(m, path, **kw)(fn)
            return fn
        return decorator

    def add_api_route(self, path: str, endpoint: Callable, *, methods: list[str] | None = None, **kw) -> None:
        self.api_route(path, methods=methods or ["GET"], **kw)(endpoint)

    def add_api_websocket_route(self, path: str, endpoint: Callable, name: str | None = None, **kw) -> None:
        self.websocket(path, name=name, **kw)(endpoint)


def _merge_route(kw: dict, tags: list, dependencies: list, responses: dict | None = None) -> dict:
    """Options of a router (or include_router) put in front of those of its route."""
    return {**kw, "tags": tags + list(kw.get("tags") or []),
            "dependencies": dependencies + list(kw.get("dependencies") or []),
            "responses": {**(responses or {}), **(kw.get("responses") or {})}}


def _merge_options(kw: dict, *outer: dict) -> dict:
    """The options that a route leaves open come from its router, then from include_router."""
    kw = dict(kw)
    for o in outer:
        for k in ("response_class", "generate_unique_id_function", "deprecated"):
            if kw.get(k) is None and o.get(k) is not None:
                kw[k] = o[k]
        if not o.get("include_in_schema", True):
            kw["include_in_schema"] = False
    return kw


def _frontend_spec(path: str, directory: Any, fallback: str | None, check_dir: Any, routers_deps: Any) -> tuple:
    where = f"frontend({path!r}, directory={str(directory)!r})"
    if not path.startswith("/"):
        raise SalamaError(f"{where}: the path must start with '/'")
    if "{" in path:
        raise SalamaError(f"{where}: the path cannot have parameters")
    if fallback not in ("auto", "index.html", "404.html", None):
        raise SalamaError(f"{where}: fallback={fallback!r} must be 'auto', 'index.html', '404.html' or None")
    if routers_deps:  # FastAPI runs them for these files too: serving without them could show what a login protects
        raise SalamaError(f"{where}: files are served by Rust, without running dependencies=[...] of the app or router. "
                          f"Call frontend() on an app or router without dependencies, or serve private files from a route "
                          f"with FileResponse")
    folder = _FsPath(directory).absolute()
    if not folder.is_dir():
        problem = f"{where}: folder {folder} does not exist"
        if check_dir is True or (check_dir == "auto" and os.environ.get("FASTAPI_ENV") != "development"):
            raise SalamaError(f"{problem}; build the frontend first, or pass check_dir=False")
        if check_dir == "auto":
            warnings.warn(problem, stacklevel=4)
    elif check_dir and fallback in ("index.html", "404.html") and not (folder / fallback).is_file():
        raise SalamaError(f"{where}: fallback={fallback!r}, but {folder / fallback} does not exist")
    return ("/" + path.strip("/"), os.path.realpath(folder), "index.html", fallback or "")


class APIRouter(_RouteMethods):
    """Group routes under a prefix, tags and dependencies, then `app.include_router(router)` (like FastAPI)."""

    def __init__(self, prefix: str = "", tags: list[str] | None = None, dependencies: list[Depends] | None = None,
                 responses: dict | None = None, *, default_response_class: type | None = None,
                 deprecated: bool | None = None, include_in_schema: bool = True,
                 generate_unique_id_function: Callable | None = None, route_class: type | None = None):
        if prefix and not prefix.startswith("/"):
            raise SalamaError(f"APIRouter(prefix={prefix!r}): the prefix must start with '/'")
        self.prefix = prefix.rstrip("/")
        self.tags = list(tags or [])
        self.dependencies = list(dependencies or [])
        self.responses = dict(responses or {})
        self._options = {"response_class": default_response_class, "deprecated": deprecated,
                         "include_in_schema": include_in_schema, "generate_unique_id_function": generate_unique_id_function}
        #: a subclass of salama.routing.APIRoute with its own get_route_handler(), for the routes added from now on
        self.route_class = route_class
        #: salama.routing.APIRoute and APIWebSocketRoute objects; changes count until the router is included
        self.routes: list = []

    def _add(self, method: str, path: str, fn: Any, kw: dict) -> None:
        from .routing import _Frontend, APIRoute, APIWebSocketRoute
        if method == "FRONTEND":
            self.routes.append(_Frontend(path, fn))
        elif method == "WEBSOCKET":
            self.routes.append(APIWebSocketRoute(path, fn, **kw))
        else:
            self.routes.append((kw.get("route_class") or APIRoute)(path, fn, methods=[method], **kw))

    def route(self, method: str, path: str, **kw) -> Callable[[Callable], Callable]:
        def decorator(fn: Callable) -> Callable:
            options = kw if self.route_class is None else {"route_class": self.route_class, **kw}
            self._add(method.upper(), self.prefix + path, fn, dict(options))
            return fn

        return decorator

    def include_router(self, router: "APIRouter", prefix: str = "", tags: list[str] | None = None,
                       dependencies: list[Depends] | None = None, responses: dict | None = None, *,
                       default_response_class: type | None = None, deprecated: bool | None = None,
                       include_in_schema: bool = True, generate_unique_id_function: Callable | None = None) -> None:
        if router is self:
            raise SalamaError("include_router(): the router would be included in itself")
        for entry in router._collect(prefix, tags, dependencies, responses, {
                "response_class": default_response_class, "deprecated": deprecated, "include_in_schema": include_in_schema,
                "generate_unique_id_function": generate_unique_id_function}):
            method, path, fn, kw = entry
            self._add(method, self.prefix + path, fn, kw)

    def url_path_for(self, name: str, /, **path_params: Any) -> URLPath:
        """The path of one of this router's routes, as Salama.url_path_for: with the prefix of the router, but
        without the one it is included with."""
        from .routing import WebSocketRoute
        names = [(r.name, r.path, "websocket" if isinstance(r, WebSocketRoute) else "http") for r in self.routes]
        found, wanted = _path_by_name(names, name, path_params)
        if found is None:
            raise NoMatchFound(f"{name!r} takes the path parameters {' or '.join(dict.fromkeys(wanted))}, "
                               f"not ({', '.join(path_params)})" if wanted else f"no route of this router is named {name!r}")
        return found

    def frontend(self, path: str, *, directory: Any, fallback: str | None = "auto", check_dir: Any = "auto") -> None:
        """Like Salama.frontend, under the prefix of this router."""
        spec = _frontend_spec(path, directory, fallback, check_dir, self.dependencies)
        self._add("FRONTEND", self.prefix + spec[0], spec, {})

    def _collect(self, prefix: str, tags, dependencies, responses, options: dict | None = None) -> list[tuple]:
        """This router's routes as whoever includes it sees them."""
        from .routing import APIRoute, APIWebSocketRoute
        out = []
        deps = list(dependencies or []) + self.dependencies
        for r in self.routes:
            path = _join_path(prefix, r.path)
            if isinstance(r, APIRoute):
                kw = _merge_route(r._meta, list(tags or []) + self.tags, deps, {**(responses or {}), **self.responses})
                kw = _merge_options(kw, self._options, options or {})
                out += [(m, path, r.endpoint, kw) for m in sorted(r.methods)]
            elif isinstance(r, APIWebSocketRoute):
                out.append(("WEBSOCKET", path, r.endpoint, {**r._meta, "dependencies": deps + list(r._meta.get("dependencies") or [])}))
            elif hasattr(r, "spec"):
                if deps:
                    _frontend_spec(r.path, r.spec[1], "auto", False, deps)
                out.append(("FRONTEND", path, r.spec, {}))
            else:
                raise SalamaError(f"router.routes has {r!r}, which is not a route of salama.routing")
        return out

    def websocket(self, path: str, **kw):
        """Like Salama.websocket."""
        def decorator(fn: Callable) -> Callable:
            self._add("WEBSOCKET", self.prefix + path, fn, dict(kw))
            return fn
        return decorator


def _networks(proxies: Any) -> list[str]:
    import ipaddress
    out = []
    for p in proxies:
        try:
            out.append("*" if p == "*" else str(ipaddress.ip_network(p, strict=False)))
        except ValueError:
            raise SalamaError(f"Salama(trusted_proxies=): {p!r} is not an IP address or a network like "
                              f"'10.0.0.0/8'") from None
    return out


class Salama(_RouteMethods):
    def __init__(self, title: str = "Salama API", version: str = "0.0.1", lifespan: Callable | None = None,
                 cache_max_bytes: int = 64 * 1024 * 1024, cache_entry_max_bytes: int = 1024 * 1024,
                 max_body_bytes: int = 16 * 1024 * 1024, header_timeout: float = 30.0, body_timeout: float = 60.0,
                 max_connections: int = 10_000, *, description: str = "", summary: str | None = None,
                 dependencies: list[Depends] | None = None, docs_url: str | None = "/docs",
                 openapi_url: str | None = "/openapi.json", openapi_tags: list[dict] | None = None,
                 trusted_proxies: list[str] | str = ("127.0.0.1", "::1"), contact: dict | None = None,
                 license_info: dict | None = None, terms_of_service: str | None = None, servers: list[dict] | None = None,
                 swagger_ui_parameters: dict | None = None, responses: dict | None = None,
                 default_response_class: type | None = None, exception_handlers: dict | None = None,
                 generate_unique_id_function: Callable | None = None):
        """dependencies: run for every route. docs_url / openapi_url: None turns the page off.

        lifespan: like FastAPI's, an async context manager factory `lifespan(app)`; code before
        `yield` runs at start-up and code after it at shutdown. salama enters it once on *every*
        event loop (per-loop resources such as database pools belong there). What it stores in
        `app.state`, or yields as a dict (then in `request.state`), is the one of the handler's loop.

        trusted_proxies: addresses or networks ("10.0.0.0/8") of proxies in front of salama, "*" = any.
        Only their X-Forwarded-For / X-Forwarded-Proto headers set `request.client` and the https of
        `request.url`; from anyone else they are ignored, because a client can write anything there.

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
        self._names: list[tuple[str, str, str]] = []  # (name, path, "http" or "websocket"), for url_for
        self._loop_startup: list[Callable] = []
        self._loop_shutdown: list[Callable] = []
        self._startup: list[Callable] = []
        self._shutdown: list[Callable] = []
        self._lifespan = lifespan
        self._middleware: list[Callable] = []
        self._sessions: Any = None  # the SessionMiddleware
        self._guard: tuple = (None, True, False)  # checked first, in Rust: allowed hosts, www redirect, https only
        self._cors: tuple | None = None
        self._meta: dict[tuple[str, str], dict] = {}
        self._statics: list[tuple[str, str, str, str | None, bool]] = []  # the last one: see frontend()
        self._unique_id = generate_unique_id_function
        self._mounts: list[tuple[str, Salama, str | None, int]] = []  # (prefix, app, name, routes before it)
        self._images: list[tuple] = []
        self._gzip: tuple[int, int] | None = None
        self._module = sys._getframe(1).f_globals.get("__name__", "__main__")
        self.description, self.summary, self.openapi_tags = description, summary, openapi_tags
        self.docs_url, self.openapi_url = docs_url, openapi_url
        self.state = AppState()
        self._trusted_proxies = _networks([trusted_proxies] if isinstance(trusted_proxies, str) else trusted_proxies)
        self._lifespan_states: dict[Any, dict] = {}  # event loop -> what its lifespan yielded
        self._server = "127.0.0.1"
        #: {dependency: replacement}, for tests (as in FastAPI)
        self.dependency_overrides: dict[Callable, Callable] = {}
        self._dependencies = list(dependencies or [])
        self._exception_handlers: dict[Any, Callable] = {}
        for exc, fn in (exception_handlers or {}).items():
            self.add_exception_handler(exc, fn)
        self._info = {k: v for k, v in (("termsOfService", terms_of_service), ("contact", contact), ("license", license_info)) if v}
        self.servers = list(servers or [])
        self._swagger = dict(swagger_ui_parameters or {})
        self._responses, self._response_class = dict(responses or {}), default_response_class
        self._rebuild: dict[tuple[str, str], Callable] = {}  # route -> makes it again (dependency_overrides)
        self.route_class: type | None = None  # as APIRouter(route_class=...), for the routes of the app itself

    def __reduce__(self):
        # Worker processes re-import the app module and look the app up by name.
        mod = sys.modules.get(self._module)
        for name, value in vars(mod or object()).items():
            if value is self:
                return (_find_app, (self._module, name))
        raise pickle.PicklingError("app.run(workers=N) needs the app defined at module level")

    # -- route registration -------------------------------------------------
    def route(self, method: str, path: str, *, response_model: Any = _MISSING, status_code: int | None = None,
              tags: list[str] | None = None, summary: str | None = None, cache: float | None = None,
              vary: list[str] | None = None, dependencies: list[Depends] | None = None, description: str | None = None,
              response_description: str | None = None, responses: dict | None = None, deprecated: bool | None = None,
              include_in_schema: bool = True, operation_id: str | None = None, name: str | None = None,
              response_class: type | None = None, response_model_exclude_none: bool = False,
              response_model_exclude_unset: bool = False, response_model_exclude_defaults: bool = False,
              response_model_include: Any = None, response_model_exclude: Any = None,
              response_model_by_alias: bool = True,
              generate_unique_id_function: Callable | None = None, route_class: type | None = None) -> Callable[[Callable], Callable]:
        """Register a handler. `response_model` filters and serializes the result (and documents it);
        without it a `-> Model` return annotation is used, as in FastAPI (`response_model=None`
        turns that off). `status_code` is the success status (e.g. 201), `tags` group routes in
        /docs, `dependencies=[Depends(f)]` run first and their results are not used.
        A handler that yields sends each item as a line of JSON, or as an event with
        `response_class=EventSourceResponse`.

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

        own_class = route_class or self.route_class
        options = {} if own_class is None else {k: v for k, v in dict(
            response_model=response_model, status_code=status_code, tags=tags, summary=summary, dependencies=dependencies,
            description=description, responses=responses, deprecated=deprecated, include_in_schema=include_in_schema,
            operation_id=operation_id, name=name, response_class=response_class).items() if v is not None}

        def decorator(fn: Callable) -> Callable:
            from . import _streams
            from .routing import custom_handler, run_custom
            shape = _PATH_PARAM.sub("{}", path)
            for m, p, *_, other in self._routes:
                if m == method.upper() and _PATH_PARAM.sub("{}", p) == shape:
                    raise SalamaError(f"{fn.__name__}(): {method.upper()} {path} is already handled by {other}(); "
                                    f"remove one of them or give it a different path")
            hints_return = None
            model = response_model
            stream = _streams.kind_of(response_class or self._response_class) if _streams.yields(fn) else None
            if stream is not None:
                if cache is not None:
                    raise SalamaError(f"{fn.__name__}(): cache= cannot be used with a handler that yields")
                model = None
            if model is _MISSING:
                model = None
                hints_return = _hints(fn).get("return")
                if hints_return is not None and _holds_model(hints_return) and not _holds_response(hints_return):
                    model = hints_return
            meta = {
                "tags": list(tags or []), "summary": summary, "status_code": status_code or 200, "doc": description or inspect.getdoc(fn),
                "cache": float(cache or 0), "vary": vary_list, "response_class": response_class or self._response_class, "responses": {**self._responses, **(responses or {})},
                "response_description": response_description, "deprecated": deprecated, "include_in_schema": include_in_schema,
                "operation_id": operation_id, "by_alias": response_model_by_alias, "name": name or fn.__name__,
                "unique_id": generate_unique_id_function or self._unique_id, "endpoint": fn,
                "fields": {k: v for k, v in (("include", response_model_include), ("exclude", response_model_exclude)) if v is not None},
                "exclude": [k for k, on in (("exclude_none", response_model_exclude_none), ("exclude_unset", response_model_exclude_unset),
                                            ("exclude_defaults", response_model_exclude_defaults)) if on],
            }
            adapter = None
            if model is not None:
                try:
                    from pydantic import TypeAdapter
                    from pydantic.errors import PydanticUserError
                except ImportError:
                    raise SalamaError(f"{fn.__name__}(): response_model needs pydantic; `pip install pydantic`") from None
                try:
                    adapter = TypeAdapter(model)
                except PydanticUserError as e:
                    raise SalamaError(f"{fn.__name__}(): response_model={_type_name(model)} is not supported "
                                    f"({str(e).splitlines()[0]}). Use {_SUPPORTED_TYPES}") from None
            meta["response"] = adapter
            meta["stream"] = (stream, _streams.item_adapter(fn, stream)) if stream is not None else None
            meta["custom"] = custom = custom_handler(own_class, path, fn, method.upper(), options)
            meta["returns"] = hints_return if adapter is None else None  # `-> bool`: only documented
            all_deps = [*self._dependencies, *(dependencies or [])]
            meta["dependencies"], meta["response_model"] = all_deps, model

            def build() -> tuple:
                plan, deps, info = self._plan_route(path, fn, all_deps)
                handler, is_async = fn, inspect.iscoroutinefunction(fn)
                if stream is not None:
                    handler, is_async = self._stream_handler(fn, deps, info["names"], meta, info["response"], info["tasks"]), True
                elif adapter is not None or meta["status_code"] != 200 or meta["response_class"] is not None or info["response"] or info["tasks"]:
                    handler, is_async = _wrap_output(fn, lambda finish: self._with_dependencies(fn, deps, info["names"], finish=finish), adapter,
                                                     meta, fn.__name__, info["response"], info["tasks"])
                elif deps:
                    handler, is_async = self._with_dependencies(fn, deps, info["names"])
                meta["guard"] = guard = _guard(deps, info) if deps else None
                if info["checks"]:
                    handler = _wrap_input(handler, is_async, info["checks"], guard)
                if custom is not None:
                    handler, is_async, plan = _customized(custom, run_custom, handler, is_async, plan)
                meta["params"] = info["params"]
                meta["security"] = info["security"]
                meta["models"] = info["models"]
                return (method.upper(), path, handler, plan, is_async, fn.__name__)

            built = build()
            plan = built[3]
            if cache is not None:
                # a cached answer is served to every caller: it may depend only on path, query and vary headers
                for m in meta["models"]:
                    if m.source != "query":
                        raise SalamaError(f"{fn.__name__}(): cache= cannot be used with {m.source} parameters read as a "
                                        f"model ({m.__name__}): declare each one, and list the headers in vary=")
                for n, src, *_ in plan:
                    if src == "request" and n != _REQ:
                        raise SalamaError(f"{fn.__name__}(): cache= cannot be used with a Request parameter "
                                        f"('{n}'): the cached answer would ignore what the handler reads from it")
                    hname = n.replace("_", "-").lower()
                    if (src == "header" and hname not in {v.lower() for v in vary_list}
                            and hname not in ("authorization", "cookie", "proxy-authorization")):
                        raise SalamaError(f"{fn.__name__}(): cache= with header parameter '{n}': add "
                                        f"vary=[{n.replace('_', '-')!r}] so each value gets its own cached answer "
                                        f"(Authorization and Cookie requests are never cached)")
            got = {p[5] for p in plan if p[1] == "path"} | {p[0] for p in plan if p[1] == "path"}
            for missing in sorted(set(_PATH_PARAM.findall(path)) - got):
                raise SalamaError(f"{fn.__name__}(): the path {path!r} has {{{missing}}} but the function has no "
                                f"parameter '{missing}'; add `{missing}: str` (or int) to {fn.__name__}()")
            self._routes.append(built)
            self._names.append((name or fn.__name__, path, "http"))
            self._rebuild[(method.upper(), path)] = build
            self._meta[(method.upper(), path)] = meta
            return fn

        return decorator

    def websocket(self, path: str, *, max_message: int = 1 << 20, queue: int = 256, slow: str = "drop",
                  ping_interval: float = 20, idle_timeout: float = 60, origins: list[str] | None = None,
                  inbox: int = 64, dependencies: list[Depends] | None = None, name: str | None = None):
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
            hints = _hints(fn)
            ws_names = [n for n in inspect.signature(fn).parameters
                        if _unwrap_optional(hints.get(n, str))[0] is WebSocket]
            if not ws_names:
                raise SalamaError(f"{fn.__name__}(): add a parameter `ws: WebSocket` to the websocket handler")
            for m, p, *_, other in self._routes:
                if m == "WEBSOCKET" and p == path:
                    raise SalamaError(f"{fn.__name__}(): websocket {path} is already handled by {other}()")
            plan, deps, info = self._plan_route(path, fn, [*self._dependencies, *(dependencies or [])])
            if info["response"] or info["tasks"]:
                raise SalamaError(f"{fn.__name__}(): a websocket handler cannot take Response or BackgroundTasks")
            handler = fn
            if deps:
                handler, _ = self._with_dependencies(fn, deps, info["names"], True)
            if info["checks"]:
                handler = _wrap_input(handler, True, info["checks"])

            async def ws_handler(**kw):
                via = _WS_VIA.get()
                for n in ws_names:
                    if via is None:
                        ws = kw[n] = WebSocket(kw[n])
                    else:
                        from ._asgi import ViaWebSocket
                        ws = kw[n] = ViaWebSocket(kw[n], *via)
                try:
                    await handler(**kw)
                except WebSocketDisconnect:  # the client left: a normal end, as in Starlette
                    pass
                except WebSocketException as e:
                    await ws.close(e.code, e.reason)
                finally:
                    if _WS_WATCH and (w := _WS_WATCH.get(ws.headers.get("sec-websocket-key", ""))) is not None:
                        w.done.set()

            self._routes.append(("WEBSOCKET", path, ws_handler, plan, True, fn.__name__))
            self._names.append((name or fn.__name__, path, "websocket"))
            self._meta[("WEBSOCKET", path)] = {"tags": [], "summary": None, "status_code": 101, "response": None, "endpoint": fn,
                                               "doc": inspect.getdoc(fn), "cache": 0.0, "vary": [], "ws": spec}
            return fn

        return decorator

    def include_router(self, router: "APIRouter", prefix: str = "", tags: list[str] | None = None,
                       dependencies: list[Depends] | None = None, responses: dict | None = None, *,
                       default_response_class: type | None = None, deprecated: bool | None = None,
                       include_in_schema: bool = True, generate_unique_id_function: Callable | None = None) -> None:
        """Add every route of `router` (like FastAPI's app.include_router)."""
        options = {"response_class": default_response_class, "deprecated": deprecated, "include_in_schema": include_in_schema,
                   "generate_unique_id_function": generate_unique_id_function}
        for method, path, fn, kw in router._collect(prefix, tags, dependencies, responses, options):
            if method == "FRONTEND":
                self._add_frontend(("/" + path.strip("/"), *fn[1:]))
            elif method == "WEBSOCKET":
                self.websocket(path, **kw)(fn)
            else:
                self.route(method, path, **kw)(fn)

    # -- the FastAPI spelling of things that live in Rust here ----------------
    def add_middleware(self, middleware_class: type, *args: Any, **options: Any) -> None:
        """CORSMiddleware, GZipMiddleware, TrustedHostMiddleware and HTTPSRedirectMiddleware (from
        salama.middleware) switch on the Rust versions; SessionMiddleware adds `request.session`; your own are
        subclasses of BaseHTTPMiddleware. Any other class is ASGI middleware (`async def __call__(self, scope,
        receive, send)`), which also runs around WebSockets."""
        kind = getattr(middleware_class, "__salama_middleware__", None)
        if kind == "cors":
            options.setdefault("allow_methods", ("GET",))
            options.setdefault("allow_headers", ())
            options.setdefault("allow_origins", ())
            if options.pop("allow_origin_regex", None):
                raise SalamaError("CORSMiddleware: allow_origin_regex is not supported yet; list the origins in allow_origins")
            methods = options["allow_methods"]
            if "*" in methods:
                options["allow_methods"] = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
            self.add_cors(**options)
        elif kind == "gzip":
            self.add_gzip(options.get("minimum_size", 500), options.get("compresslevel", 6))
        elif kind == "http":
            self._middleware.append(middleware_class(self, **options).dispatch)
        elif kind == "session":
            if self._sessions is not None:
                raise SalamaError("add_middleware(SessionMiddleware): the app already has one")
            self._sessions = middleware_class(self, **options)
        elif kind == "hosts":
            hosts = options.pop("allowed_hosts", None) or ["*"]
            if isinstance(hosts, str):
                raise SalamaError(f"TrustedHostMiddleware: allowed_hosts must be a list: [{hosts!r}]")
            for h in hosts:
                if h != "*" and ("*" in h[1:] or h.startswith("*") and not h.startswith("*.")):
                    raise SalamaError(f"TrustedHostMiddleware: {h!r}: a wildcard must look like '*.example.com'")
                if ":" in h and not h.startswith("[") or "/" in h:
                    raise SalamaError(f"TrustedHostMiddleware: {h!r}: write only the host name, without scheme or port")
            www = options.pop("www_redirect", True)
            if options:
                raise TypeError(f"TrustedHostMiddleware has no option {next(iter(options))!r}")
            self._guard = (None if "*" in hosts else [h.lower() for h in hosts], bool(www), self._guard[2])
        elif kind == "https":
            self._guard = (*self._guard[:2], True)
        else:
            from ._asgi import adapt
            self._middleware.append(adapt(middleware_class, args, options))

    def mount(self, path: str, app: Any, name: str | None = None) -> None:
        """`app.mount("/static", StaticFiles(directory="static"))`, or another Salama app:
        `app.mount("/admin", admin)`. That app has its own middleware, exception handlers and docs
        (/admin/docs) and sees paths without the prefix; the middleware of this app runs around it.
        As in FastAPI, routes declared before the mount go first, and the lifespan of a mounted app does not run."""
        if isinstance(app, Salama):
            prefix = "/" + path.strip("/") if path.strip("/") else ""
            if "{" in prefix:
                raise SalamaError(f"mount({path!r}): a mounted app cannot have path parameters in its prefix; "
                                  f"use APIRouter and app.include_router")
            if app is self or self in app._all_mounted():
                raise SalamaError(f"mount({path!r}): the app would be mounted in itself")
            if any(p == prefix for p, *_ in self._mounts):
                raise SalamaError(f"mount({path!r}): another app is already mounted there")
            self._mounts.append((prefix, app, name, len(self._routes)))
            return
        folder = getattr(app, "_salama_folder", None)
        if folder is not None and type(app).get_response is not _static_files().get_response:
            self._mount_python_files(path, app, name)
            return
        if folder is None:
            raise SalamaError(f"mount({path!r}): only another Salama app or StaticFiles (from salama.staticfiles) can be "
                              f"mounted; an ASGI or WSGI app of another framework cannot run in salama")
        self.mount_static(path, folder)
        self._statics[-1] = (*self._statics[-1][:4], bool(app.html))
        if name:
            self._names.append((name, "/" + path.strip("/") + ("/" if path.strip("/") else "") + "{path:path}", "http"))

    def _mount_python_files(self, path: str, files: Any, name: str | None) -> None:
        """A subclass of StaticFiles with its own get_response()."""
        import urllib.parse

        prefix = "/" + path.strip("/") if path.strip("/") else ""

        async def serve(request: Request) -> Any:
            rest = request.path[len(request.root_path) + len(prefix):]
            parts = urllib.parse.unquote(rest).split("/")
            return await files.get_response(os.path.normpath(os.path.join(*parts)), request.scope)

        @self.get(prefix + "/{path:path}", name=name, include_in_schema=False, response_model=None)
        async def static_file(path: str, request: Request):
            return await serve(request)

        taken = {(m, p) for m, p, *_ in self._routes}
        for root in dict.fromkeys((prefix or "/", prefix + "/")):
            if ("GET", root) not in taken:
                @self.get(root, include_in_schema=False, response_model=None)
                async def static_root(request: Request):
                    return await serve(request)

    def url_path_for(self, name: str, /, **path_params: Any) -> URLPath:
        """The path of a route by its name (`name=`, else the function's): `app.url_path_for("item", item_id=5)`.
        Values are percent-encoded. `mount(..., name="static")`: `url_path_for("static", path="app.css")`."""
        found, wanted = _path_by_name(self._names, name, path_params)
        if found is not None:
            return found
        for prefix, app, mount, _ in self._mounts:
            if mount is not None and name == mount and path_params.keys() == {"path"}:
                return URLPath(f"{prefix}/{_quote(str(path_params['path']).lstrip('/'), safe='/~!$&()*+,;=:@' + chr(39))}", "http")
            inner = name if mount is None else name[len(mount) + 1:] if name.startswith(mount + ":") else None
            if inner is not None:
                try:
                    url = app.url_path_for(inner, **path_params)
                except NoMatchFound:
                    continue
                return URLPath(prefix + url, url.protocol)
        if wanted:
            raise NoMatchFound(f"{name!r} takes the path parameters {' or '.join(dict.fromkeys(wanted))}, "
                               f"not ({', '.join(path_params)})")
        close = difflib.get_close_matches(name, [n for n, *_ in self._names], 1)
        raise NoMatchFound(f"no route is named {name!r}{f'; did you mean {close[0]!r}?' if close else ''}")

    def on_event(self, event: str) -> Callable[[Callable], Callable]:
        """`@app.on_event("startup")` / `("shutdown")`, once per process. New code: use lifespan=."""
        if event not in ("startup", "shutdown"):
            raise SalamaError(f"on_event({event!r}): use 'startup' or 'shutdown'")

        def decorator(fn: Callable) -> Callable:
            (self._startup if event == "startup" else self._shutdown).append(fn)
            return fn

        return decorator

    def exception_handler(self, exc: Any) -> Callable[[Callable], Callable]:
        """`@app.exception_handler(MyError)`: `(request, exc) -> response` for errors raised by
        handlers and dependencies. `exc` is an exception class or the status code of an
        HTTPException: 404 and 405 also for paths without a route. RequestValidationError
        changes the 422 answers."""
        def decorator(fn: Callable) -> Callable:
            self.add_exception_handler(exc, fn)
            return fn

        return decorator

    def add_exception_handler(self, exc: Any, fn: Callable) -> None:
        if not (isinstance(exc, int) or isinstance(exc, type) and issubclass(exc, Exception)):
            raise SalamaError(f"exception_handler({exc!r}): give an exception class or a status code")
        self._exception_handlers[exc] = fn

    def _handler_for(self, e: BaseException) -> Callable | None:
        if isinstance(e, HTTPException) and e.status_code in self._exception_handlers:
            return self._exception_handlers[e.status_code]
        return next((self._exception_handlers[c] for c in type(e).__mro__ if c in self._exception_handlers), None)

    def _with_exception_handlers(self, route: tuple) -> tuple:
        method, path, handler, plan, is_async, name = route
        req_name = next((n for n, src, *_ in plan if src == "request"), None)
        hidden = req_name is None
        if hidden:
            plan = plan + [(_REQ, "request", "any", False, None)]
            req_name = _REQ
        find = self._handler_for

        if is_async:
            async def guarded(**values):
                request = values.pop(req_name) if hidden else values[req_name]
                try:
                    return await handler(**values)
                except Exception as e:
                    fn = find(e)
                    if fn is None:
                        raise
                    _add_body(e, request)
                    out = fn(request, e)
                    return await out if inspect.isawaitable(out) else out
        else:
            def guarded(**values):
                request = values.pop(req_name) if hidden else values[req_name]
                try:
                    return handler(**values)
                except Exception as e:
                    fn = find(e)
                    if fn is None:
                        raise
                    _add_body(e, request)
                    return _drive(fn(request, e))
        return (method, path, guarded, plan, is_async, name)

    def _all_mounted(self) -> "list[Salama]":
        return [a for _, app, *_ in self._mounts for a in (app, *app._all_mounted())]

    def _overrides(self) -> list[dict]:
        """dependency_overrides of this app and the mounted ones."""
        return [dict(a.dependency_overrides) for a in (self, *self._all_mounted())]

    def _fallback(self, middleware: list) -> tuple | None:
        """The route that answers unknown paths, wrong methods and invalid input when the app has something to
        say about them: middleware, or an exception handler for these errors. Otherwise Rust answers alone, except
        for invalid input of a route with dependencies (which may refuse it first) or a route_class."""
        from .routing import run_custom
        mine = (404, 405, HTTPException, RequestValidationError, Exception)
        everything = bool(middleware) or any(e in self._exception_handlers for e in mine)
        special = [m for m in self._meta.values() if m.get("guard") or m.get("custom")]
        if not everything and not special:
            return None

        def problem_of(request: Any) -> tuple:
            """(guard, custom, errors) of a 422"""
            problem = request._problem()
            if problem is None:
                raise HTTPException(404)
            if isinstance(problem, str):
                raise HTTPException(405, headers={"Allow": problem})
            path = re.sub(r"\{\*(\w+)\}", r"{\1:path}", request._missed)
            meta = self._meta.get((request.method, path)) or self._meta.get(("GET", path)) or {}
            return meta.get("guard"), meta.get("custom"), problem

        def answer(request: Any) -> None:
            guard, _, problem = problem_of(request)
            if guard is not None:
                guard[0](request._values())
            raise RequestValidationError(problem)

        async def answer_async(request: Any) -> Any:
            guard, custom, problem = problem_of(request)

            async def refuse() -> None:
                if guard is not None:
                    if guard[1]:
                        await guard[0](request._values())
                    else:  # a `def` dependency may block
                        await asyncio.to_thread(guard[0], request._values())
                raise RequestValidationError(problem)
            return await (refuse() if custom is None else run_custom(custom, request, refuse))

        code = [*middleware, *self._exception_handlers.values()]
        is_async = (any(m.get("custom") or m["guard"][1] for m in special)
                    or any(inspect.iscoroutinefunction(f) for f in code) and all(inspect.iscoroutinefunction(m) for m in middleware))
        return ("FALLBACK" if everything else "GUARD", "/", answer_async if is_async else answer,
                [("request", "request", "any", False, None)], is_async, "fallback")

    def frontend(self, path: str, *, directory: Any, fallback: str | None = "auto", check_dir: Any = "auto") -> None:
        """Serve a built frontend (React, Vue...) from Rust, where nothing else matches, as FastAPI's app.frontend().

        For a missing file: `404.html` if the folder has one, else `index.html` when a browser asks for a page
        (so /settings works in a single-page app). fallback="index.html", "404.html" or None picks one.
        A relative `directory` is relative to the current folder. It must exist, unless FASTAPI_ENV=development
        (then it is a warning) or check_dir=False. Middleware does not run for these files."""
        self._add_frontend(_frontend_spec(path, directory, fallback, check_dir, self._dependencies))

    def _add_frontend(self, spec: tuple) -> None:
        if self._dependencies:
            _frontend_spec(spec[0], spec[1], "auto", False, self._dependencies)
        if any(s[0] == spec[0] and s[3] is not None for s in self._statics):
            raise SalamaError(f"frontend({spec[0]!r}): another frontend is already there")
        self._statics.append((*spec, False))

    @property
    def routes(self) -> list:
        """The HTTP routes, as `salama.routing.APIRoute`. Setting `route.operation_id` changes the OpenAPI document."""
        from .routing import APIRoute
        return [APIRoute._of(m, p, self._meta[(m, p)]["endpoint"], self._meta[(m, p)], self._meta[(m, p)]["name"])
                for m, p, *_ in self._routes if m != "WEBSOCKET" and "endpoint" in self._meta.get((m, p), {})]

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
        self._statics.append((prefix if prefix == "/" else prefix, str(folder.resolve()), index, None, False))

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
                 allow_headers: list[str] = ("*",), allow_credentials: bool = False, max_age: int = 600,
                 expose_headers: list[str] = ()) -> None:
        """Native CORS: preflight answered in Rust, headers added in Rust."""
        if allow_credentials and "*" in allow_origins:
            raise SalamaError("add_cors(allow_origins=['*'], allow_credentials=True) would let any website read "
                            "responses of logged-in users; list the allowed origins instead")
        self._cors = (list(allow_origins), list(allow_methods), list(allow_headers), allow_credentials, max_age, list(expose_headers))

    def middleware(self, kind: str = "http") -> Callable[[Callable], Callable]:
        """FastAPI-style middleware: `(request, call_next) -> Response`.

        Runs in Python around the handler, after Rust routing and validation; 404, 405 and 422
        answers pass through it too, static files do not. The last one added is the outermost.
        Use `async def` if any route is `async def`.
        """
        if kind != "http":
            raise ValueError("only 'http' middleware is supported")

        def decorator(fn: Callable) -> Callable:
            self._middleware.append(fn)
            return fn

        return decorator

    def _with_middleware(self, route: tuple, inner: "Salama | None" = None) -> tuple:
        """`inner`: the mounted app the route belongs to, if it is not one of this app."""
        method, path, handler, plan, is_async, name = route
        req_name = next((n for n, src, *_ in plan if src == "request"), None)
        hidden = req_name is None
        if hidden:
            plan = plan + [(_REQ, "request", "any", False, None)]
            req_name = _REQ
        mws = self._middleware  # the last one added is the outermost, as in FastAPI
        any_async_mw = any(inspect.iscoroutinefunction(m) for m in mws)
        asgi = any(hasattr(m, "_salama_ws") for m in mws)
        if is_async or asgi:
            for m in mws:
                if not inspect.iscoroutinefunction(m):
                    if not is_async:
                        raise SalamaError(f"middleware {m.__name__}() is a plain `def`; together with ASGI middleware it must be "
                                        f"`async def {m.__name__}(request, call_next)`")
                    raise SalamaError(f"middleware {m.__name__}() is a plain `def`, but route {name}() is `async def`; "
                                    f"write it as `async def {m.__name__}(request, call_next)` and "
                                    f"`await call_next(request)`")

        found = self._scope_route(inner or self, method, path) if asgi else None

        def to_response(out: Any) -> Response:
            return out if isinstance(out, (Response, StreamingResponse, ProxyStream)) else _response_of(out)

        if is_async or any_async_mw:
            async def wrapped(**values):
                request = values.pop(req_name) if hidden else values[req_name]
                if inner is not None:
                    request._set_app(self)
                if asgi:
                    seen = found
                    if (missed := request._missed) is not None:  # a 422: the route is known
                        seen = self._scope_route(inner or self, "GET" if request.method == "HEAD" else request.method,
                                                 re.sub(r"\{\*(\w+)\}", r"{\1:path}", missed))
                    request.scope.update(seen, app=self)

                async def endpoint(_req):
                    if inner is not None:
                        request._set_app(inner)
                        if asgi:
                            request.scope["app"] = inner
                    try:
                        # a `def` route may block: not on the event loop
                        out = handler(**values) if is_async else await asyncio.to_thread(handler, **values)
                        if inspect.isawaitable(out):
                            out = await out
                    except (HTTPException, RequestValidationError) as e:
                        return e._salama_as_response()
                    return to_response(out)

                call = endpoint
                for mw in mws:
                    call = (lambda m, n: (lambda r: m(r, n)))(mw, call)
                return await call(request)

            return (method, path, wrapped, plan, True, name)

        def wrapped_sync(**values):
            request = values.pop(req_name) if hidden else values[req_name]
            if inner is not None:
                request._set_app(self)

            def endpoint(_req):
                if inner is not None:
                    request._set_app(inner)
                try:
                    return to_response(handler(**values))
                except (HTTPException, RequestValidationError) as e:
                    return e._salama_as_response()

            call = endpoint
            for mw in mws:
                call = (lambda m, n: (lambda r: m(r, n)))(mw, call)
            return call(request)

        return (method, path, wrapped_sync, plan, False, name)

    @staticmethod
    def _scope_route(owner: "Salama", method: str, path: str) -> dict:
        """What Starlette's router adds to the scope: `route` and `endpoint`; nothing for a 404 or the docs."""
        from .routing import APIRoute
        meta = owner._meta.get((method, path))
        if meta is None or "endpoint" not in meta:
            return {}
        return {"endpoint": meta["endpoint"], "route": APIRoute._of(method, path, meta["endpoint"], meta, meta.get("name") or meta["endpoint"].__name__)}

    def _websocket_middleware(self, route: tuple, apps: tuple) -> tuple:
        """The ASGI middleware of `apps` (nearest first) around a WebSocket route of this app."""
        mws = [(app, m) for app in apps for m in app._middleware if hasattr(m, "_salama_ws")]
        if not mws:
            return route
        from ._asgi import run_websocket
        method, path, handler, plan, is_async, name = route
        req_name = next((n for n, src, *_ in plan if src == "request"), None)
        hidden = req_name is None
        if hidden:
            plan, req_name = plan + [(_REQ, "request", "any", False, None)], _REQ
        found = self._scope_route(self, method, path)

        async def wrapped(**values):
            request = values.pop(req_name) if hidden else values[req_name]
            request.scope.update(found)
            try:
                await run_websocket([m for _, m in mws], request, lambda: handler(**values))
            finally:  # the handler may not have run
                if _WS_WATCH and (w := _WS_WATCH.get(request.headers.get("sec-websocket-key", ""))) is not None:
                    w.done.set()
        return (method, path, wrapped, plan, True, name)

    def _make_scope(self, request: Any) -> dict:
        from ._asgi import make_scope
        return make_scope(request)

    def _scope_headers(self, scope: dict) -> Headers:
        from ._asgi import scope_headers
        return scope_headers(scope)

    def _from_scope(self, request: Any, name: str) -> Any:
        scope = request._scope
        if scope is None or name not in scope:
            raise AssertionError(f"AuthenticationMiddleware must be installed to access request.{name}")
        return scope[name]

    def _session_of(self, request: Any) -> Any:
        """`request.session`: of the nearest app around the route that has a SessionMiddleware. Read when first used."""
        if (scope := request._scope) is not None and "session" in scope:  # from an ASGI middleware
            return scope["session"]
        for app in self._chain(request.app):
            if app._sessions is not None:
                mine = request._sessions
                if app not in mine:
                    mine[app] = app._sessions.load(request)
                mine[app].accessed = True
                return mine[app]
        raise AssertionError("SessionMiddleware must be installed to access request.session: "
                             "app.add_middleware(SessionMiddleware, secret_key=...) from salama.middleware.sessions")

    def _chain(self, app: Any) -> "list[Salama]":
        """`app` and the apps it is mounted in, up to this one; [] if it is not in here."""
        if app is self:
            return [self]
        for _, sub, *_ in self._mounts:
            if inner := sub._chain(app):
                return [*inner, self]
        return []

    def _with_sessions(self, route: tuple) -> tuple:
        method, path, handler, plan, is_async, name = route
        req_name = next((n for n, src, *_ in plan if src == "request"), None)
        hidden = req_name is None
        if hidden:
            plan = plan + [(_REQ, "request", "any", False, None)]
            req_name = _REQ

        def finish(request: Any, out: Any, error: Any) -> Any:
            session = request._sessions.get(self)
            if session is None:  # nobody asked for it
                if error is not None:
                    raise error
                return out
            if error is not None:
                out = error._salama_as_response()
            elif not isinstance(out, (Response, StreamingResponse, ProxyStream)):
                out = _response_of(out)
            return self._sessions.save(session, out)

        if is_async:
            async def wrapped(**values):
                request = values.pop(req_name) if hidden else values[req_name]
                out = error = None
                try:
                    out = await handler(**values)
                except (HTTPException, RequestValidationError) as e:
                    error = e
                return finish(request, out, error)
        else:
            def wrapped(**values):
                request = values.pop(req_name) if hidden else values[req_name]
                out = error = None
                try:
                    out = handler(**values)
                except (HTTPException, RequestValidationError) as e:
                    error = e
                return finish(request, out, error)
        return (method, path, wrapped, plan, is_async, name)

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

    def _plan_route(self, path: str, fn: Callable, extra: list[Depends]) -> tuple:
        """(plan, dependencies, info) of a route; `extra`: its `dependencies=`, which run first."""
        info: dict = {"checks": [], "response": None, "tasks": None, "params": {}, "names": {}, "security": [], "models": []}
        plan: list = []
        seen: dict = {}
        deps: dict[str, _Dep] = {}
        for i, d in enumerate(extra):
            if not isinstance(d, Depends) or d.dependency is None:
                raise SalamaError(f"{fn.__name__}(): dependencies= takes a list of Depends(function), got {d!r}")
            deps[f"__dep{i}"] = self._dep(path, d, None, plan, seen, info)
        own, info["names"] = self._plan(path, fn, plan, seen, info)
        bodies = [p for p in plan if p[1] == "body"]
        forms = [p for p in plan if p[1] == "form"]
        if bodies and forms:
            raise SalamaError(f"{fn.__name__}(): '{bodies[0][0]}' comes from a JSON body and '{forms[0][0]}' from a "
                              f"form, but a request has only one body; add Form() to '{bodies[0][0]}' too")
        embedded = _embedded(bodies)
        checks = []
        for name, src, adapter, wire, default, factory in info["checks"]:
            if src == "form":
                loc = ("body",) if isinstance(adapter, _FormModel) else ("body", wire)
            else:
                loc = (src, wire) if src != "body" or embedded else ("body",)
            checks.append((name, adapter, loc, default, factory))
        info["checks"] = checks
        return plan, {**deps, **own}, info

    def _dep(self, path: str, dep: Depends, tp: Any, plan: list, seen: dict, info: dict,
             scopes: tuple[str, ...] = ()) -> _Dep:
        fn = dep.dependency
        if fn is None:  # Depends(): the parameter's type
            fn = typing.get_args(tp)[0] if typing.get_origin(tp) is typing.Annotated else tp
        fn = self.dependency_overrides.get(fn, fn)
        own = getattr(dep, "scopes", ())
        scopes = tuple(dict.fromkeys((*scopes, *own)))
        if isinstance(fn, _SecurityBase):
            info["security"].append((fn, scopes))
            if type(fn).__call__ is _SecurityBase.__call__:
                fn = fn._check
        sub, names = self._plan(path, fn, plan, seen, info, scopes)
        out = _Dep(fn, names, sub, dep.use_cache)
        if own or any(isinstance(d.key, tuple) for d in sub.values()):  # another result for other scopes
            out.key = (out.fn, *sorted(scopes))
        return out

    def _plan(self, path: str, fn: Callable, plan: list, seen: dict, info: dict, scopes: tuple[str, ...] = ()):
        """Build the request plan: (name, source, kind, required, default, name in the request,
        embed) per parameter.

        Parameters of dependencies are merged into the same plan. Functions that declare a parameter in the same
        way share it; one with another type or default is apart, as in FastAPI: "limit" and "limit:2".
        `seen`: {name: [(declaration, name in the plan)]}.
        Returns ({param name: _Dep}, {name of any other param: name in the plan}).
        """
        path_names = set(_PATH_PARAM.findall(path))
        fn_name = getattr(fn, "__name__", type(fn).__name__)
        hints = _hints(fn)
        deps: dict[str, _Dep] = {}
        names: dict[str, str] = {}
        for name, p in inspect.signature(fn).parameters.items():
            if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
                raise SalamaError(f"{fn_name}(): *{name} cannot be filled from a request; name each parameter "
                                  f"(a decorator on it may be missing functools.wraps)")
            default = p.default
            tp = hints.get(name, str)
            # FastAPI's Annotated style: `x: Annotated[int, Query(ge=1)] = 1`, `db: Annotated[Pool, Depends(get_db)]`
            meta = typing.get_args(tp)[1:] if typing.get_origin(tp) is typing.Annotated else ()
            dep = default if isinstance(default, Depends) else next((m for m in meta if isinstance(m, Depends)), None)
            if dep is not None:
                deps[name] = self._dep(path, dep, tp, plan, seen, info, scopes)
                continue
            if _unwrap_optional(tp)[0] is SecurityScopes:
                deps[name] = _Dep(functools.partial(SecurityScopes, scopes), {}, {}, False)
                deps[name].key = (SecurityScopes, *scopes)
                continue
            inner, optional = _unwrap_optional(tp)
            if inner is Response or inner is BackgroundTasks:  # one for the whole request
                key = "response" if inner is Response else "tasks"
                info[key] = names[name] = info[key] or name
                continue
            known = seen.setdefault(name, [])
            key = next((k for d, k in known if _same_param(d, (tp, default))), None)
            if key is not None:
                names[name] = key
                continue
            key = names[name] = name if not known else f"{name}:{len(known) + 1}"
            known.append(((tp, default), key))
            if inner is Request or inner is WebSocket:
                plan.append((key, "request", "any", False, None))
                continue
            marker = next((m for m in meta if isinstance(m, _Marker)), None)
            extra: list = []
            if isinstance(default, _Marker):
                marker = default
                default = default.default
                extra = [marker]  # not part of the type hint, so add its limits here
            source = marker.source if marker is not None else None
            if source in ("query", "header", "cookie") and _is_model(inner):
                read = _ParamModel(source, inner)
                info["models"].append(read)
                deps[name] = _Dep(read, {_REQ: _REQ}, {}, False)
                del names[name]
                known.pop()
                if _REQ not in seen:
                    seen[_REQ] = [((Request, inspect.Parameter.empty), _REQ)]
                    plan.append((_REQ, "request", "any", False, None))
                continue
            if source is None:
                if name in path_names:
                    source = "path"
                elif _file_type(tp) is UploadFile:
                    source = "form"
                elif _is_model(inner) or _is_sequence(inner) or (typing.get_origin(inner) or inner) is dict:
                    source = "body"
                else:
                    source = "query"
            factory = marker.default_factory if marker is not None else None
            has_default = default is not inspect.Parameter.empty or factory is not None
            required = not has_default and not optional
            if default is inspect.Parameter.empty:
                default = None
            wire = (marker.alias if marker is not None else None) or (name.replace("_", "-") if source == "header" else name)
            try:
                try:
                    if source == "form":
                        kind = _form_kind(tp, marker)
                        if kind[0] != "pydantic" and _file_type(tp) is None:
                            kind = _constrain(kind, _constraints(extra))
                    else:
                        kind = _constrain(_kind(tp), _constraints(extra))
                except _NeedsPydantic:
                    kind = _pydantic_kind(tp, marker, source)
            except TypeError as e:
                raise SalamaError(f"{fn_name}(): parameter '{name}' has type {_type_name(tp)}, "
                                f"which Salama does not support ({e}). Use {_SUPPORTED_TYPES}") from None
            adapter = kind[1] if kind[0] == "pydantic" else None
            if adapter is not None or factory is not None:
                info["checks"].append((key, source, adapter, wire, default, factory))
                default = _MISSING
            info["params"][key] = (tp, marker)
            plan.append((key, source, kind, required, default if has_default or default is _MISSING else None, wire,
                         bool(getattr(marker, "embed", False))))
        return deps, names

    @staticmethod
    def _with_dependencies(fn: Callable, deps: dict[str, _Dep], names: dict[str, str], force_async: bool = False,
                           finish: Callable | None = None, stream: Callable | None = None) -> tuple[Callable, bool]:
        """Wrap `fn` so dependencies are resolved (once per request) before it runs. `names`: its own
        parameters, {name: name in the plan}. `finish(result, values)` makes the answer while they are still open. `stream(generator, close, values)` makes it for a handler that
        yields; they stay open until it calls `await close(error)`."""
        def any_async(ds: dict[str, _Dep]) -> bool:
            return any(d.is_async or any_async(d.deps) for d in ds.values())

        fn_async = inspect.iscoroutinefunction(fn)
        is_async = force_async or fn_async or any_async(deps)

        if not is_async:
            def resolve(d: _Dep, values: dict, cache: dict, cleanup: list):
                if d.use_cache and d.key in cache:
                    return cache[d.key]
                kw = {n: values[k] for n, k in d.args.items()}
                for n, sub in d.deps.items():
                    kw[n] = resolve(sub, values, cache, cleanup)
                if d.is_gen:
                    gen = d.fn(**kw)
                    result = next(gen)
                    cleanup.append(gen)
                else:
                    result = d.fn(**kw)
                cache[d.key] = result
                return result

            def sync_handler(**values):
                cache: dict = {}
                cleanup: list = []
                exc = None
                try:
                    kw = {n: values[k] for n, k in names.items()}
                    for n, d in deps.items():
                        v = resolve(d, values, cache, cleanup)
                        if not n.startswith("__dep"):  # dependencies=[...]: only run
                            kw[n] = v
                    out = fn(**kw)
                    return out if finish is None else finish(out, values)
                except BaseException as e:
                    exc = e
                    raise
                finally:
                    _finish_deps(cleanup, exc)

            return sync_handler, False

        async def aresolve(d: _Dep, values: dict, cache: dict, cleanup: list):
            if d.use_cache and d.key in cache:
                return cache[d.key]
            kw = {n: values[k] for n, k in d.args.items()}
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
            cache[d.key] = result
            return result

        async def async_handler(**values):
            cache: dict = {}
            cleanup: list = []
            exc, streaming = None, False
            try:
                kw = {n: values[k] for n, k in names.items()}
                for n, d in deps.items():
                    v = await aresolve(d, values, cache, cleanup)
                    if not n.startswith("__dep"):  # dependencies=[...]: only run
                        kw[n] = v
                if stream is not None:
                    out = stream(fn(**kw), lambda error: _afinish_deps(cleanup, error), values)
                    streaming = True
                    return out
                if fn_async:
                    out = await fn(**kw)
                    return out if finish is None else finish(out, values)

                def call() -> tuple:  # a `def` route may block, and so may its response_model (lazy loading)
                    out = fn(**kw)
                    ready = finish is not None and not inspect.isawaitable(out)
                    return (finish(out, values) if ready else out), ready
                out, ready = await asyncio.to_thread(call)
                if inspect.isawaitable(out):
                    out = await out
                return out if finish is None or ready else finish(out, values)
            except BaseException as e:
                exc = e
                raise
            finally:
                if not streaming:
                    await _afinish_deps(cleanup, exc)

        return async_handler, True

    def _stream_handler(self, fn: Callable, deps: dict, names: dict, meta: dict, response_param: str | None, tasks_param: str | None) -> Callable:
        """The handler of a route that yields."""
        from ._streams import encoder, respond
        kind, item = meta["stream"]
        encode = encoder(kind, item, {"by_alias": meta["by_alias"], **{k: True for k in meta["exclude"]}, **meta["fields"]})

        def stream(gen: Any, close: Callable, values: dict) -> StreamingResponse:
            resp = values[response_param] if response_param is not None else None
            status = (resp.status_code if resp is not None else None) or meta["status_code"]
            tasks = values[tasks_param] if tasks_param is not None else None
            out = respond(gen, close, kind, encode, meta["response_class"], status, tasks)
            if resp is not None:
                out.headers.update(resp.headers)
                out._cookies.extend(resp._cookies)
            return out

        inner, _ = self._with_dependencies(fn, deps, names, True, stream=stream)
        if response_param is None and tasks_param is None:
            return inner

        async def handler(**values):
            if response_param is not None:
                values[response_param] = Response(status_code=None)
            if tasks_param is not None:
                values[tasks_param] = BackgroundTasks()
            return await inner(**values)
        return handler

    # -- OpenAPI from the same plan ----------------------------------------
    def openapi(self) -> dict:
        paths: dict[str, dict] = {}
        components: dict[str, dict] = {}
        schemes: dict[str, dict] = {}
        from .encoders import jsonable_encoder
        from . import _streams
        from .routing import APIRoute, generate_unique_id

        def with_default(schema: dict, required: bool, default: Any) -> dict:
            if required or default is None or "$ref" in schema and not isinstance(default, (str, int, float)):
                return schema
            try:
                return {**schema, "default": jsonable_encoder(default)}
            except Exception:  # a default that has no JSON form is not documented
                return schema

        def named(schema: dict, unique: str) -> dict:
            """The fields of a form or of several body parameters as a schema of its own, for generated clients."""
            components[f"Body_{unique}"] = {**schema, "title": f"Body_{unique}"}
            return {"$ref": f"#/components/schemas/Body_{unique}"}

        def schema_of(name: str, kind: Any, params: dict) -> dict:
            tp, marker = params.get(name, (None, None))
            if kind[0] == "pydantic":
                out = _adapter_schema(kind[1], components)
            elif kind[0] in ("model", "list", "optional") and tp is not None and _holds_model(tp):
                try:
                    out = _adapter_schema(_pydantic_kind(tp, None, "body")[1], components) or _openapi_schema(kind)
                except TypeError:  # no pydantic
                    out = _openapi_schema(kind)
            else:
                out = _openapi_schema(kind)
            if marker is not None:
                out = {**out, **{k: v for k in ("title", "description", "examples") if (v := getattr(marker, k))},
                       **(marker.json_schema_extra or {})}
            return out

        for method, path, _, plan, _, name in self._routes:
            if method == "WEBSOCKET":  # not part of OpenAPI
                continue
            meta = self._meta.get((method, path), {})
            if not meta.get("include_in_schema", True) or path.startswith("/_salama/"):
                continue
            known = meta.get("params", {})
            code = str(meta.get("status_code", 200))
            ok: dict[str, Any] = {"description": meta.get("response_description")
                                  or (http.HTTPStatus(int(code)).phrase if code.isdigit() else "OK")}
            rclass = meta.get("response_class")
            if meta.get("stream") is not None:
                kind, item = meta["stream"]
                ok["content"] = _streams.openapi_content(kind, item and _adapter_schema(item, components, "serialization"))
                if not ok["content"]:
                    del ok["content"]
            elif rclass is not None and not issubclass(rclass, JSONResponse):
                ok["content"] = {"text/html" if issubclass(rclass, HTMLResponse) else "text/plain": {"schema": {"type": "string"}}}
            elif meta.get("response") is not None:
                ok["content"] = {"application/json": {"schema": _adapter_schema(meta["response"], components, "serialization")}}
            elif meta.get("returns") is not None and not _holds_response(meta["returns"]):
                try:
                    from pydantic import TypeAdapter
                    ok["content"] = {"application/json": {"schema": _adapter_schema(TypeAdapter(meta["returns"]), components, "serialization")}}
                except Exception:  # no pydantic, or a type that it does not know
                    pass
            unique = meta.get("operation_id")
            if not unique:
                unique = (meta.get("unique_id") or generate_unique_id)(
                    APIRoute._of(method, _REST_PARAM.sub(r"{\1}", path), meta.get("endpoint"), meta, meta.get("name") or name))
            op: dict[str, Any] = {"operationId": unique, "responses": {code: ok}}
            if any(s != "request" for _, s, *_ in plan) or meta.get("models"):
                components.setdefault("HTTPValidationError", _HTTP_VALIDATION_ERROR)
                components.setdefault("ValidationError", _VALIDATION_ERROR)
                op["responses"]["422"] = {"description": "Validation Error", "content": {"application/json": {
                    "schema": {"$ref": "#/components/schemas/HTTPValidationError"}}}}
            for c, extra in meta.get("responses", {}).items():
                extra = dict(extra)
                model = extra.pop("model", None)
                if model is not None:
                    from pydantic import TypeAdapter
                    extra.setdefault("content", {"application/json": {"schema": _adapter_schema(TypeAdapter(model), components)}})
                extra.setdefault("description", http.HTTPStatus(int(c)).phrase if str(c).isdigit() else "Response")
                op["responses"][str(c)] = extra
            if meta.get("tags"):
                op["tags"] = meta["tags"]
            if meta.get("deprecated"):
                op["deprecated"] = True
            doc = meta.get("doc")
            if meta.get("summary") or doc:
                op["summary"] = meta.get("summary") or doc.splitlines()[0]
            if doc:
                op["description"] = doc
            params = []
            for n, s, k, req, _d, *rest in plan:
                marker = known.get(n, (None, None))[1]
                if s in ("body", "form", "request") or n.startswith("__") or (marker is not None and not marker.include_in_schema):
                    continue
                param = {"name": rest[0] if rest else n, "in": s, "required": req or s == "path",
                         "schema": with_default(schema_of(n, k, known), req or s == "path", _d)}
                if marker is not None and marker.description:
                    param["description"] = marker.description
                if marker is not None and marker.deprecated:
                    param["deprecated"] = True
                params.append(param)
            for m in meta.get("models", ()):
                params += m.openapi(components)
            params = list({(x["in"], x["name"]): x for x in reversed(params)}.values())[::-1]
            if params:
                op["parameters"] = params
            bodies = [p for p in plan if p[1] == "body"]
            body = list({p[5]: p for p in bodies}.values())
            if body:
                if _embedded(bodies):
                    schema = named({"type": "object", "properties": {
                        p[5]: with_default(schema_of(p[0], p[2], known), p[3], p[4]) for p in body},
                        **({"required": need} if (need := [p[5] for p in body if p[3]]) else {})}, unique)
                else:
                    schema = schema_of(body[0][0], body[0][2], known)
                op["requestBody"] = {"required": any(p[3] for p in body), "content": {"application/json": {"schema": schema}}}
            form = [p for p in plan if p[1] == "form"]
            if form:
                models = [p for p in form if isinstance(p[2][1], _FormModel)]
                fields = [p for p in form if p not in models]
                parts = [schema_of(p[0], p[2], known) for p in models]
                if fields:
                    parts.append(named({"type": "object", "properties": {
                        p[5]: with_default(schema_of(p[0], p[2], known), p[3], p[4]) for p in fields},
                        **({"required": need} if (need := [p[5] for p in fields if p[3]]) else {})}, unique))
                files = any(p[2][1].has_files for p in models) or any(_file_type(known[p[0]][0]) for p in fields)
                ctype = "multipart/form-data" if files else "application/x-www-form-urlencoded"
                op["requestBody"] = {"required": any(p[3] for p in form),
                                     "content": {ctype: {"schema": parts[0] if len(parts) == 1 else {"allOf": parts}}}}
            needs: dict[str, list] = {}
            for scheme, scopes in meta.get("security", ()):
                schemes[scheme.scheme_name] = scheme.model
                needs[scheme.scheme_name] = list(dict.fromkeys((*needs.get(scheme.scheme_name, ()), *scopes)))
            if needs:
                op["security"] = [{name: scopes} for name, scopes in needs.items()]
            paths.setdefault(_REST_PARAM.sub(r"{\1}", path), {})[method.lower()] = op
        info = {"title": self.title, "version": self.version}
        if self.summary:
            info["summary"] = self.summary
        if self.description:
            info["description"] = self.description
        info.update(self._info)
        out = {"openapi": "3.1.0", "info": info, **({"servers": self.servers} if self.servers else {}), "paths": paths}
        if components or schemes:
            out["components"] = {**({"schemas": components} if components else {}),
                                 **({"securitySchemes": schemes} if schemes else {})}
        if self.openapi_tags:
            out["tags"] = self.openapi_tags
        return out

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
        for app in (self, *self._all_mounted()):
            if app is not self and app._images:
                raise SalamaError(f"images() of the mounted app {app.title!r}: call it on the main app")
            for r in app._routes:
                if self._middleware and r[0] != "WEBSOCKET":
                    self._with_middleware(r)
        for _, app, *_ in self._mounts:
            app._check_middleware()

    def _build(self, outer: "tuple[Salama, ...]" = (), root: str = "") -> tuple[list, int, list]:
        """What Rust needs of this app: (routes, how many are its own, mounted apps). `outer`: the apps it is
        mounted in, the nearest first; their middleware runs around these routes too."""
        if self.dependency_overrides:
            routes = [self._rebuild[(r[0], r[1])]() if (r[0], r[1]) in self._rebuild else r for r in self._routes]
        else:
            routes = list(self._routes)
        count = len(routes)
        taken = {(r[0], r[1]) for r in routes}

        def page(path: str, answer: Callable) -> None:
            routes.append(("GET", path, answer, [], False, "docs"))

        if self.openapi_url and ("GET", self.openapi_url) not in taken:
            spec = self.openapi()
            if root and all(s.get("url") != root for s in self.servers):
                spec["servers"] = [{"url": root}, *self.servers]
            page(self.openapi_url, lambda: spec)
        if self.openapi_url and self.docs_url and ("GET", self.docs_url) not in taken:
            back = self.docs_url.rstrip("/") + "/oauth2-redirect"
            docs = _DOCS_HTML.format(title=html.escape(self.title), url=_json.dumps(root + self.openapi_url),
                                     more=_json.dumps(self._swagger).replace("<", "\\u003c"), redirect=_json.dumps(root + back))
            page(self.docs_url, lambda: HTMLResponse(docs))
            flows = [f for m in self._meta.values() for s, _ in m.get("security", ()) for f in s.model.get("flows", ())]
            if {"authorizationCode", "implicit"} & set(flows) and ("GET", back) not in taken:
                page(back, lambda: HTMLResponse(_DOCS_REDIRECT_HTML))
        middleware = [m for app in (self, *outer) for m in app._middleware]
        fallback = self._fallback(middleware)
        if fallback:
            routes.append(fallback)
        if self._exception_handlers:
            routes = [r if r[0] == "WEBSOCKET" else self._with_exception_handlers(r) for r in routes]
        if middleware:
            cached = [root + p for (m, p), meta in self._meta.items() if meta.get("cache")]
            if cached:
                print(f"salama: warning: middleware does not run for answers served from the response cache "
                      f"({', '.join(cached[:3])}{'...' if len(cached) > 3 else ''}); do not rely on middleware "
                      f"for access control on cache= routes", file=sys.stderr)
        for app in (self, *outer):
            if app is self:
                routes = [self._websocket_middleware(r, (self, *outer)) if r[0] == "WEBSOCKET" else r for r in routes]
            if app._middleware:
                routes = [r if r[0] == "WEBSOCKET" else app._with_middleware(r, self if outer else None) for r in routes]
            if app._sessions is not None:  # around the middleware: it can use request.session too, whatever the order
                routes = [r if r[0] == "WEBSOCKET" else app._with_sessions(r) for r in routes]
        if outer and (self._lifespan or self._startup or self._shutdown or self._loop_startup or self._loop_shutdown):
            print(f"salama: warning: the lifespan and startup / shutdown functions of {self.title!r}, mounted at {root or '/'}, "
                  f"do not run (as in FastAPI); start what it needs in the lifespan of the main app", file=sys.stderr)
        out = [(r[0], _REST_PARAM.sub(r"{*\1}", r[1]), r[2], [(p[0], p[1], _rust_kind(p[2]), *p[3:]) for p in r[3]], r[4],
                self._meta.get((r[0], r[1]), {}).get("cache", 0.0),
                self._meta.get((r[0], r[1]), {}).get("vary", []),
                self._meta.get((r[0], r[1]), {}).get("ws"),
                bool((m := self._meta.get((r[0], r[1]), {})).get("guard") or m.get("custom"))) for r in routes]
        mounts = []
        for prefix, app, _, after in self._mounts:
            sub, n, deeper = app._build((self, *outer), root + prefix)
            mounts.append((prefix, after, sub, app, app._cors, app._statics, app._gzip, app._limits, n, deeper, app._guard))
        return out, count, mounts

    def _serve(self, host: str, port: int, threads: int, loops: int, on_ready: Callable[[], socket.socket],
               banner: bool = False, stop: Any = None) -> None:
        """Run the startup hooks, call on_ready (opens the port, returns the listening socket), then serve."""
        routes, count, mounts = self._build()
        salama_core.cache_configure(*self._cache_limits)

        def is_async(routes: list, mounts: list) -> bool:
            return any(r[4] for r in routes) or any(is_async(m[2], m[9]) for m in mounts)

        needs_loops = is_async(routes, mounts) or bool(self._loop_startup or self._loop_shutdown or self._lifespan)
        gil = getattr(sys, "_is_gil_enabled", lambda: True)()
        # With the GIL, extra loop threads only fight over it (measured: 2 loops were
        # ~30% slower than 1), so default to one loop; free-threaded: one per thread.
        default_loops = 1 if gil else (threads or os.cpu_count() or 1)
        nloops = (loops or default_loops) if needs_loops else 0
        if nloops > 1:
            from .sqlalchemy import _shared_engines
            if _shared_engines():
                fix = ("create_async_engine(..., poolclass=PerLoopPool) from salama.sqlalchemy gives each loop its own "
                       "connections")
                if loops:
                    print(f"salama: warning: an SQLAlchemy AsyncEngine is shared by {nloops} event loops and will fail: a "
                          f"connection works only on the loop that opened it. {fix}", file=sys.stderr)
                else:
                    print(f"salama: using 1 event loop, because the app has an SQLAlchemy AsyncEngine for all of them; to use "
                          f"every core: {fix}", file=sys.stderr)
                    nloops = 1
        event_loops: list = []
        try:
            # inside try: if loop k fails to start, the loops already started still shut down
            for i in range(nloops):
                event_loops.append(self._start_loop(i))
            for fn in self._startup:
                self._run_hook(fn, event_loops)
            salama_core.images_configure(self._images)
            sock = on_ready()
            if banner:
                print(f"Salama serving {len(self._routes)} routes on http://{host}:{port} "
                      f"(threads={threads or 'auto'}, event loops={nloops})  docs: http://{host}:{port}/docs")
            self._server = host if port == 80 else f"{host}:{port}"
            salama_core.serve(self, routes, host, port, threads, [_QUEUES[x] for x in event_loops], self._cors, sock.detach(),
                            self._statics, self._gzip, self._limits, self._trusted_proxies, stop, count, mounts, self._guard)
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
                if loop in _LOOPS:
                    _LOOPS.remove(loop)
                _QUEUES.pop(loop, None)
                _LOOP_THREADS.pop(loop).join(5)
            for fn in self._shutdown:
                try:
                    self._run_hook(fn, [])
                except Exception as e:
                    print(f"salama: on_shutdown hook failed: {e!r}", file=sys.stderr)
            if main:
                signal.signal(signal.SIGINT, old_sigint)

    @staticmethod
    def _run_hook(fn: Callable, loops: list) -> None:
        """An on_event / on_shutdown function; async ones run on the first event loop while there is one."""
        out = fn()
        if inspect.isawaitable(out):
            async def wait():
                return await out
            if loops:
                asyncio.run_coroutine_threadsafe(wait(), loops[0]).result()
            else:
                asyncio.run(wait())

    # -- called from Rust for `request.url`, `.client` and `.state` ---------
    def _url(self, scheme: str, host: str | None, path: str, query: str) -> URL:
        m = _HOST_HEADER.fullmatch(host or "")
        if m is None or int(m[1] or 0) > 65535:  # missing or nonsense
            host = self._server
        return URL(f"{scheme}://{host}{path}{'?' if query else ''}{query}")

    def _url_for(self, base_url: URL, name: str, path_params: dict | None, app: "Salama", root: str) -> URL:
        """`app`: the one that has the route of the request, mounted at `root`. Its own names go first."""
        if app is not self:
            try:
                url = app.url_path_for(name, **(path_params or {}))
                return URLPath(root + url, url.protocol).make_absolute_url(base_url)
            except NoMatchFound:
                pass
        return self.url_path_for(name, **(path_params or {})).make_absolute_url(base_url)

    _address = staticmethod(Address)
    _headers = staticmethod(Headers._lower)
    _query_params = staticmethod(QueryParams)
    _body = staticmethod(_Body)
    _json = staticmethod(awaitable)

    @staticmethod
    async def _body_stream(body: bytes):
        if body:
            yield body
        yield b""

    def _request_state(self) -> State:
        states = self._lifespan_states
        if not states:
            return State()
        mine = states.get(asyncio._get_running_loop())
        return State(next(iter(states.values())) if mine is None else mine)  # a `def` handler runs on no loop

    async def _loop_exit(self) -> None:
        """Runs on each event loop at shutdown: background tasks finish, then on_loop_shutdown
        hooks, then the lifespan exit."""
        here = asyncio.get_running_loop()
        tasks = [t for t in list(_BACKGROUND) if t.get_loop() is here]
        if tasks:
            await asyncio.wait(tasks, timeout=10)
        for fn in self._loop_shutdown:
            await fn()
        cm = _LIFESPANS.pop(asyncio.get_running_loop(), None)
        try:
            if cm is not None:
                await cm.__aexit__(None, None, None)
        finally:
            self._lifespan_states.pop(here, None)
            self.state._loop_closed(here)
            # what the app started itself and left running, as asyncio.run() does (and so uvicorn)
            left = asyncio.all_tasks() - {asyncio.current_task()}
            for t in left:
                t.cancel()
            if left:
                await asyncio.wait(left, timeout=5)
            if (fd := _QUEUES[here].fileno()) is not None:
                here.remove_reader(fd)

    def _start_loop(self, i: int) -> asyncio.AbstractEventLoop:
        try:
            import uvloop  # optional, faster loop (not available on Windows)

            loop = uvloop.new_event_loop()
        except ImportError:
            loop = asyncio.new_event_loop()
        # for `def` routes that run under async middleware or dependencies: as many at once as in FastAPI
        loop.set_default_executor(concurrent.futures.ThreadPoolExecutor(40, thread_name_prefix="salama-def"))
        if os.environ.get("SALAMA_EAGER", "1") != "0":
            # a handler that finishes without waiting (cache hit, validation error) completes
            # inside create_task, without another trip through the loop
            loop.set_task_factory(asyncio.eager_task_factory)
        # Rust threads put parsed requests in this queue; the loop itself does the Python part, so that the two
        # do not wait for each other's GIL. A loop that can watch a file descriptor is woken without the GIL.
        queue = _QUEUES[loop] = salama_core.LoopQueue(loop, functools.partial(_start_task, loop))
        if (fd := queue.fileno()) is not None:
            contextvars.Context().run(loop.add_reader, fd, queue.drain)  # requests start with an empty context
        _LOOPS.append(loop)
        ready = threading.Event()
        error: list[BaseException] = []

        def main() -> None:
            asyncio.set_event_loop(loop)
            _STARTING.set(loop)
            try:
                for fn in self._loop_startup:
                    loop.run_until_complete(fn())
                if self._lifespan is not None:
                    cm = self._lifespan(self)
                    yielded = loop.run_until_complete(cm.__aenter__())
                    _LIFESPANS[loop] = cm
                    if isinstance(yielded, dict):
                        self._lifespan_states[loop] = yielded
            except BaseException as e:  # surface startup errors to the caller
                error.append(e)
                _QUEUES.pop(loop, None)
                if loop in _LOOPS:
                    _LOOPS.remove(loop)
                if fd is not None:
                    loop.remove_reader(fd)
                loop.close()
                ready.set()
                return
            _STARTING.set(None)
            ready.set()
            try:
                loop.run_forever()
                loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
                asyncio.set_event_loop(None)
                loop.close()

        t = _LOOP_THREADS[loop] = threading.Thread(target=main, name=f"salama-loop-{i}", daemon=True)
        t.start()
        ready.wait()
        if error:
            del _LOOP_THREADS[loop]
            raise error[0]
        return loop


def __getattr__(name: str):
    if name == "FastAPI":
        raise ImportError("salama has no FastAPI class: use `from salama import Salama` and `app = Salama()`")
    raise AttributeError(f"module 'salama' has no attribute {name!r}")
