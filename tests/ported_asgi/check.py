"""ASGI middleware: the same app on FastAPI (its answers: fastapi.json) and salama."""
import asyncio
import json
import time

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient

out, log = {}, []


class Tag:
    """Adds a response header and notes what it saw, before and after."""
    def __init__(self, app, name, header="x-tag"):
        self.app, self.name, self.header = app, name, header.encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        log.append(f"{self.name} in")

        async def tagged(message):
            if message["type"] == "http.response.start":
                message["headers"] = [*message["headers"], (self.header, self.name.encode())]
                log.append(f"{self.name} {message['status']}")
            await send(message)
        try:
            await self.app(scope, receive, tagged)
        finally:
            route = scope.get("route")
            log.append(f"{self.name} out {getattr(route, 'path', None)}")


class Auth:
    def __init__(self, app, *, token):
        self.app, self.token = app, token

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            headers = dict(scope["headers"])
            if scope["path"].startswith("/private") and headers.get(b"authorization", b"").decode() != self.token:
                if scope["type"] == "websocket":
                    return await send({"type": "websocket.close", "code": 4401})
                return await plain(send, 401, b'{"no":"entry"}', b"application/json", (b"www-authenticate", b"Bearer"))
            scope["user"] = "mk"
            scope.setdefault("state", {})["trace"] = "t-1"
            scope["headers"] = [*scope["headers"], (b"x-added", b"by-auth")]
        await self.app(scope, receive, send)


async def plain(send, status, body, ctype=b"text/plain; charset=utf-8", *headers):
    await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", ctype), *headers]})
    await send({"type": "http.response.body", "body": body})


class Upper:
    """Rewrites bodies and messages: buffers a whole response, changes WebSocket text both ways."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        start, parts = None, []

        async def up(m):
            nonlocal start
            if m["type"] == "http.response.start":
                start = m
            elif m["type"] == "http.response.body":
                parts.append(m.get("body", b""))
                if not m.get("more_body"):
                    body = b"".join(parts).upper()
                    start["headers"] = [(k, v) for k, v in start["headers"] if k != b"content-length"] + [(b"content-length", str(len(body)).encode())]
                    await send(start)
                    await send({"type": "http.response.body", "body": body})
            elif m["type"] == "websocket.send" and m.get("text") is not None:
                await send({**m, "text": m["text"].upper()})
            else:
                await send(m)

        async def down():
            m = await receive()
            if m["type"] == "websocket.receive" and m.get("text"):
                m = {**m, "text": m["text"] + "!"}
            return m
        await self.app(scope, down, up)


class Limit:
    """Counts the body as it is read, and answers 413 itself."""
    class TooBig(Exception):
        pass

    def __init__(self, app, size):
        self.app, self.size = app, size

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        seen = 0

        async def counted():
            nonlocal seen
            m = await receive()
            seen += len(m.get("body", b""))
            if seen > self.size:
                raise self.TooBig
            return m
        try:
            await self.app(scope, counted, send)
        except self.TooBig:
            await plain(send, 413, b"too big")


class Errors:
    """Turns an unhandled error into an answer."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        try:
            await self.app(scope, receive, send)
        except ZeroDivisionError as e:
            log.append(type(e).__name__)
            if scope["type"] == "http":
                await plain(send, 503, b"caught")


class After:
    """Works on after the response has been sent."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        await self.app(scope, receive, send)
        if scope["type"] == "http" and scope["path"] == "/late":
            await asyncio.sleep(0.05)
            log.append("late work")


def factory(app, word="f"):
    async def run(scope, receive, send):
        log.append(word)
        await app(scope, receive, send)
    return run


def make(*middleware, http=None):
    app = FastAPI()

    @app.exception_handler(KeyError)
    async def on_key(request: Request, e: KeyError):
        return JSONResponse({"key": str(e)}, 418)

    @app.get("/sync/{n}")
    def sync(n: int, request: Request):
        return {"n": n, "user": request.scope.get("user"), "added": request.headers.get("x-added"), "trace": getattr(request.state, "trace", None)}

    @app.get("/async")
    async def a(response: Response):
        response.set_cookie("a", "1")
        response.set_cookie("b", "2")
        response.headers["x-own"] = "yes"
        return ["é", 1.5, None]

    @app.get("/private/x")
    async def private(request: Request):
        return request.user

    @app.post("/body")
    async def body(request: Request):
        return {"size": len(await request.body())}

    @app.post("/json")
    async def as_json(data: dict[str, int]):
        return sum(data.values())

    @app.get("/stream")
    async def stream():
        async def gen():
            for i in range(3):
                yield f"part {i};"
                await asyncio.sleep(0)
        return StreamingResponse(gen(), media_type="text/plain", headers={"x-s": "1"})

    @app.get("/stream-sync")
    def stream_sync():
        return StreamingResponse((f"{i}," for i in range(4)), media_type="text/csv")

    @app.get("/http-error")
    async def http_error():
        raise HTTPException(409, "clash", {"x-why": "test"})

    @app.get("/key")
    async def key():
        raise KeyError("k")

    @app.get("/zero")
    def zero():
        return 1 / 0

    @app.get("/empty", status_code=204)
    async def empty():
        return Response(status_code=204)

    @app.get("/late")
    async def late(tasks: BackgroundTasks):
        tasks.add_task(log.append, "background")
        return "ok"

    @app.websocket("/ws")
    async def ws(ws: WebSocket):
        await ws.accept()
        await ws.send_json({"user": ws.scope.get("user") if hasattr(ws, "scope") else None, "added": ws.headers.get("x-added")})
        try:
            while True:
                text = await ws.receive_text()
                if text.startswith("bye"):
                    await ws.close(4000, "done")
                    return
                await ws.send_text(f"got {text}")
        except WebSocketDisconnect as e:
            log.append(f"left {e.code}")

    @app.websocket("/private/ws")
    async def private_ws(ws: WebSocket):
        await ws.accept(subprotocol=(ws.scope["subprotocols"] or [None])[0])
        await ws.send_bytes(b"in")
        await ws.close()

    sub = FastAPI()

    @sub.get("/in/{x}")
    async def inside(x: str, request: Request):
        return [x, request.scope["root_path"], request.scope["app"] is sub]
    sub.add_middleware(Tag, "sub", header="x-sub")
    app.mount("/sub", sub)
    if http:
        app.middleware("http")(http)
    for cls, *args, options in middleware:
        app.add_middleware(cls, *args, **options)
    return app


REQUESTS = [("GET", "/sync/5"), ("GET", "/sync/x"), ("GET", "/async"), ("GET", "/private/x"), ("GET", "/private/x", {"headers": {"authorization": "t"}}), ("POST", "/body", {"content": b"12345"}),
            ("POST", "/body", {"content": b"1" * 200}), ("POST", "/json", {"json": {"a": 1, "b": 2}}), ("POST", "/json", {"json": {"a": "x"}}), ("GET", "/stream"), ("GET", "/stream-sync"), ("GET", "/http-error"),
            ("GET", "/key"), ("GET", "/empty"), ("GET", "/late"), ("GET", "/nope"), ("DELETE", "/async"), ("GET", "/sub/in/a%20b"), ("GET", "/sub/none")]
SHOWN = ("x-tag", "x-own", "x-s", "x-why", "x-sub", "www-authenticate", "x-http")


def parsed(r):
    try:
        return r.json()
    except ValueError:
        return r.text


def ask(name, app, extra=()):
    with TestClient(app, raise_server_exceptions=False) as c:
        for method, url, *kw in [*REQUESTS, *extra]:
            log.clear()
            r = c.request(method, url, **(kw[0] if kw else {}))
            if url == "/late":
                time.sleep(0.3)
            out[f"{name}: {method} {url} {str(kw)[:44] if kw else ''}"] = [
                r.status_code, parsed(r),
                {k: r.headers[k] for k in SHOWN if k in r.headers}, r.headers.get_list("set-cookie"), sorted(log)]
        for path, headers, protocols in (("/ws", {}, None), ("/private/ws", {}, None), ("/private/ws", {"authorization": "t"}, ["p1", "p2"])):
            log.clear()
            got, sent = [], str(headers)  # the client adds to them
            try:
                with c.websocket_connect(path, headers=headers, subprotocols=protocols) as ws:
                    got.append(ws.accepted_subprotocol)
                    if path == "/ws":
                        got.append(ws.receive_json())
                        ws.send_text("hi")
                        got.append(ws.receive_text())
                        ws.send_text("bye")
                        ws.receive_text()
                    else:
                        got.append(ws.receive_bytes().decode())
                        ws.receive_text()
            except Exception as e:
                got += [type(e).__name__, getattr(e, "code", None)]
            out[f"{name}: ws {path} {sent}"] = [got, sorted(log)]


async def http(request, call_next):
    r = await call_next(request)
    r.headers["x-http"] = r.headers.get("x-tag", "none")
    return r

ask("none", make())
ask("tag", make((Tag, "one", {})))
ask("stack", make((Tag, "one", {}), (Auth, {"token": "t"}), (After, {}), (factory, {"word": "w"}), (Tag, "two", {"header": "x-own"}), http=http))
ask("upper", make((Upper, {}), (Limit, 100, {})))
ask("errors", make((Errors, {}), (Tag, "one", {})), [("GET", "/zero")])
print(json.dumps(out, default=str, ensure_ascii=False))
