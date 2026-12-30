"""What ported FastAPI apps use around their routes: route classes, handlers that yield, dependencies before a 422,
`router.routes`, and responses, requests and static files used from the app's own Python code."""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))


def _same(answer: list) -> list:
    """Known differences: a `str` is sent as text (FastAPI: as JSON), and what a raw stream says it is."""
    status, kind, text, *rest = answer
    return [status, "text" if isinstance(text, str) and kind in ("", "text/plain", "application/json") else kind, text, *rest]


def _same_docs(op: list) -> list:
    params, tags, answers = op
    return [params, tags and list(dict.fromkeys(tags)), {c: v for c, v in answers.items() if v and c >= "400" or c < "300"}]


def _content(op: list) -> dict:
    return {c: v for c, v in op[2].items() if v}


def against_fastapi(check) -> None:
    """tests/app_routes.py answers as on FastAPI (routes_expected.json was recorded there)."""
    import app_routes
    from routes_cases import CASES, ask, contexts, openapi
    from salama.testclient import TestClient
    with open(os.path.join(HERE, "routes_expected.json"), encoding="utf-8") as f:
        expected = json.load(f)
    with TestClient(app_routes.app) as c:
        for name, *req in CASES:
            check(f"routes: {name}", _same(json.loads(json.dumps(ask(c, *req)))), _same(expected[name]))
        docs = json.loads(json.dumps(openapi(c.get("/openapi.json").json())))
    check("routes: the same operations in the docs", sorted(docs), sorted(expected["openapi"]))
    for op, want in expected["openapi"].items():
        got = docs.get(op, [[], None, {}])
        check(f"routes: docs of {op}", _same_docs(got)[:2] + [sorted(got[2])], _same_docs(want)[:2] + [sorted(want[2])])
        # salama says nothing about the content when the handler has no model
        check(f"routes: docs of the answers of {op}", {c: v for c, v in _content(want).items() if c in _content(got)}, _content(got))
    check("routes: which routes ask for a login", contexts(app_routes), expected["contexts"])


def by_hand(check) -> None:
    import salama
    from salama import APIRouter, NoMatchFound, Request, Response, Salama
    from salama.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
    from salama.staticfiles import StaticFiles
    from salama.testclient import TestClient

    class Spa(StaticFiles):
        async def get_response(self, path, scope):
            r = await super().get_response(path, scope)
            r.headers["x-spa"] = path.replace("\\", "/")
            if r.status_code == 404:
                r.status_code = 200
            return r

    class Stop:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if scope["type"] == "http" and scope["path"] == "/stop":
                return await JSONResponse({"stop": 1}, 413)(scope, receive, send)
            if scope["type"] == "http" and scope["path"] == "/stop-stream":
                async def parts():
                    yield "a"
                    yield "b"
                return await StreamingResponse(parts(), 206, media_type="text/csv")(scope, receive, send)
            await self.app(scope, receive, send)

    ended = []

    async def forever() -> None:
        try:
            await asyncio.sleep(3600)
        finally:
            ended.append("cancelled")

    with tempfile.TemporaryDirectory() as folder:
        site = Path(folder, "site")
        (site / "docs").mkdir(parents=True)
        (site / "index.html").write_text("home")
        (site / "docs" / "index.html").write_text("docs")
        (site / "404.html").write_text("shell")
        (site / "a.css").write_text("body{}")
        (site / ".env").write_text("secret")
        Path(folder, "outside.txt").write_text("secret")

        app = Salama()
        app.add_middleware(Stop)
        router = APIRouter(prefix="/items")

        @router.get("/{item_id}", name="one")
        def one(item_id: int):
            return item_id

        @router.get("/where/{x}")
        def where(x: str):
            return str(router.url_path_for("one", item_id=5))

        app.include_router(router, prefix="/api")

        @app.get("/slug", response_model=str)
        def slug():
            return "tea"

        @app.post("/slug", response_model=str, status_code=201)
        async def add_slug():
            return 'te"a'

        @app.get("/text")
        def text():
            return 'ชา "x"\n'

        @app.post("/text", status_code=201)
        async def text_201():
            return "tea"

        @app.put("/text")
        def text_with(response: Response):
            response.headers["x-a"] = "1"
            return "tea"

        @app.patch("/text", response_class=PlainTextResponse)
        def text_plain():
            return "tea"

        @app.delete("/text")
        def text_response():
            return Response("tea")

        @app.get("/cookie")
        def cookie(response: Response):
            response.set_cookie("a", "1", secure=True, samesite="none", partitioned=True)
            response.delete_cookie("b", partitioned=True)
            return {}

        @app.get("/file/{kind}")
        def file(kind: str):
            return FileResponse(site / "a.css", filename="a b.css" if kind == "space" else "a.css",
                                content_disposition_type="inline" if kind == "inline" else "attachment")

        @app.post("/number")
        async def number(body: dict):
            return body

        @app.get("/task")
        async def task():
            app.state.task = asyncio.create_task(forever())
            await asyncio.sleep(0)
            return {}

        app.mount("/site", Spa(directory=site, html=True))
        app.mount("/plain", StaticFiles(directory=site, html=True))
        app.mount("/no404", StaticFiles(directory=site))

        before = list(salama._LOOPS)  # a client that another section left open
        with TestClient(app, follow_redirects=False) as c:
            def get(path, method="GET", **kw):
                r = c.request(method, path, **kw)
                return [r.status_code, r.headers.get("content-type", "").split(";")[0], r.text]

            check("router.url_path_for", get("/api/items/where/x")[2], '"/items/5"')
            check("response_model=str is JSON", get("/slug"), [200, "application/json", '"tea"'])
            check("response_model=str, status", get("/slug", "POST"), [201, "application/json", '"te\\"a"'])
            check("a str is JSON", get("/text"), [200, "application/json", '"ชา \\"x\\"\\n"'])
            for method, want in (("POST", [201, "application/json", '"tea"']), ("PUT", [200, "application/json", '"tea"']),
                                 ("PATCH", [200, "text/plain", "tea"]), ("DELETE", [200, "text/plain", "tea"])):
                check(f"a str: {method}", get("/text", method), want)
            check("partitioned cookies", ["; Partitioned" in v for v in c.get("/cookie").headers.get_list("set-cookie")], [True, True])
            for kind, want in (("space", "attachment; filename*=utf-8''a%20b.css"), ("plain", 'attachment; filename="a.css"'),
                               ("inline", 'inline; filename="a.css"')):
                check(f"FileResponse name: {kind}", c.get(f"/file/{kind}").headers["content-disposition"], want)
            check("a response as an ASGI app", get("/stop"), [413, "application/json", '{"stop":1}'])
            check("a stream as an ASGI app", get("/stop-stream"), [206, "text/csv", "ab"])

            for path, want in (("/site/", [200, "text/html", "home"]), ("/site/docs/", [200, "text/html", "docs"]),
                               ("/site/a.css", [200, "text/css", "body{}"]), ("/site/nope", [200, "text/html", "shell"])):
                check(f"own get_response(): {path}", get(path), want)
            r = c.get("/site/docs?q=1")
            check("own get_response(): folder", [r.status_code, r.headers["location"], r.headers["x-spa"]],
                  [307, "http://testserver/site/docs/?q=1", "docs"])
            for path in ("/site/.env", "/site/%00", "/site/%2e%2e/outside.txt", "/site/docs/%2e%2e/%2e%2e/outside.txt",
                         "/site/..%5coutside.txt", "/site/.env::$DATA", "/site/a.css::$DATA", "/site/a.css.", "/plain/.env", "/plain/%2e%2e/outside.txt"):
                r = c.get(path)
                check(f"static files: {path} stays hidden", [r.status_code, "secret" in r.text], [404, False])
            r = c.get("/site/a.css")
            for name, value, want in (("if-none-match", r.headers["etag"], 304), ("if-none-match", '"x"', 200),
                                      ("if-modified-since", r.headers["last-modified"], 304), ("if-modified-since", "nonsense", 200)):
                check(f"own get_response(): {name} {want}", c.get("/site/a.css", headers={name: value}).status_code, want)
            check("own get_response(): POST", get("/site/a.css", "POST")[0], 405)
            check("html=True: 404.html", get("/plain/nope"), [404, "text/html", "shell"])
            check("html=True: a file", get("/plain/a.css"), [200, "text/css", "body{}"])
            check("html=False: no 404.html", get("/no404/nope"), [404, "application/json", '{"detail":"Not Found"}'])
            for n in (1.6778336978210935, 4.4215825892125356, 5e-324, 1.7976931348623157e308, 0.1):
                check(f"JSON keeps every digit of {n}", c.post("/number", json={"n": n}).json(), {"n": n})
            c.get("/task")
            loops = [x for x in salama._LOOPS if x not in before]
        check("the event loops are closed at shutdown", [bool(loops), all(x.is_closed() for x in loops)], [True, True])
        check("tasks still running at shutdown are cancelled", ended, ["cancelled"])

        f = FileResponse(site / "a.css")
        check("FileResponse has a path and no body", [f.path == site / "a.css", hasattr(f, "body")], [True, False])

    for name, args, message in (("two", {}, "no route of this router is named 'two'"),
                                ("one", {}, "'one' takes the path parameters (item_id), not ()")):
        try:
            got = router.url_path_for(name, **args)
        except NoMatchFound as e:
            got = str(e)
        check(f"router.url_path_for: {message}", got, message)

    r = JSONResponse({"a": "é"})
    check("response.body before it is sent", [r.body, r.media_type], ['{"a":"é"}'.encode(), "application/json"])
    check("response.body of text", [HTMLResponse("x").body, HTMLResponse("x").media_type], [b"x", "text/html"])
    r.set_cookie("a", "1")
    check("response.raw_headers", [k for k, _ in r.raw_headers], [b"content-type", b"set-cookie", b"content-length"])
    r.body = b"other"
    check("response.body can be set", r.body, b"other")

    r = Request({"type": "http", "headers": [(b"Host", b"h.com"), (b"cookie", b"a=1; b=2")], "scheme": "https", "path": "/a b",
                 "query_string": b"x=1&x=2", "method": "PUT", "client": ("1.2.3.4", 5), "path_params": {"id": "7"}})
    check("Request(scope)", [str(r.url), str(r.base_url), r.method, dict(r.cookies), r.query_params.getlist("x"), r.client.host,
                             r.path_params, r.headers["HOST"]],
          ["https://h.com/a%20b?x=1&x=2", "https://h.com/", "PUT", {"a": "1", "b": "2"}, ["1", "2"], "1.2.3.4", {"id": "7"}, "h.com"])
    r.state.user = 1
    check("Request(scope): state", r.scope["state"], {"user": 1})
    r = Request({"type": "http", "headers": [], "path": "/p", "server": ("srv", 8080)})
    check("Request(scope): no Host header", [str(r.url), r.client], ["http://srv:8080/p", None])
    r = Request({"type": "http", "headers": []})
    check("Request(scope): only headers", [dict(r.cookies), r.headers.get("x")], [{}, None])


def routes_tests(check) -> None:
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    against_fastapi(check)
    by_hand(check)
