"""app.frontend() and operation ids: the same requests on FastAPI (its answers: fastapi.json) and salama."""
import json
import os
import pathlib
import tempfile
import warnings

from fastapi import APIRouter
from fastapi import FastAPI as App
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

out = {}
root = pathlib.Path(tempfile.mkdtemp())
for d, files in {"a": ["index.html", "assets/a.js", "docs/index.html", "a b.txt"], "b": ["index.html", "404.html"], "c": ["x.txt"]}.items():
    for f in files:
        p = root / d / f; p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(f"{d}:{f}".encode())
H = {"accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
def ask(name, app, reqs):
    with TestClient(app, follow_redirects=False, raise_server_exceptions=False) as c:
        for m, u, *h in reqs:
            r = c.request(m, u, headers=h[0] if h else {})
            out[f"{name} {m} {u} {h[0]['accept'][:24] if h else ''}"] = [r.status_code, r.text, r.headers.get("content-type", "").split(";")[0] if r.content else "", r.headers.get("location", "").replace("http://testserver", "")]
def mk(**kw):
    app = App(**kw)
    @app.get("/api/items")
    def items(): return [1]
    @app.get("/slash/")
    def slash(): return 2
    return app
R = [("GET", "/"), ("GET", "/", H), ("GET", "/assets/a.js"), ("HEAD", "/assets/a.js"), ("GET", "/assets"), ("GET", "/assets", H), ("GET", "/docs2"), ("GET", "/settings/me", H), ("GET", "/settings/me"),
     ("GET", "/missing.js", {"accept": "*/*"}), ("GET", "/docs/x", H), ("GET", "/a%20b.txt"), ("POST", "/assets/a.js"), ("POST", "/nope"), ("DELETE", "/"), ("POST", "/api/items"), ("GET", "/api/items"), ("GET", "/api/items/"),
     ("GET", "/slash"), ("GET", "/api/none", H), ("GET", "/x", {"accept": "text/html;q=0"}), ("GET", "/x", {"accept": "image/png, text/html;q=0.1"}), ("GET", "/openapi.json/zz", H)]
for d in "abc":
    for fb in ("auto", None) + (("index.html",) if d != "c" else ()) + (("404.html",) if d == "b" else ()):
        app = mk(docs_url=None); app.frontend("/", directory=root / d, fallback=fb); ask(f"{d} {fb}", app, R if fb == "auto" else R[:14])
app = mk(); app.frontend("/", directory=root / "a"); app.frontend("/admin", directory=root / "b")
r = APIRouter(prefix="/r"); r.frontend("/", directory=root / "a"); r.frontend("/deep/", directory=root / "c"); app.include_router(r, prefix="/v1")
ask("many", app, [("GET", u, H) for u in ("/admin", "/admin/", "/admin/zz", "/adminx", "/v1/r", "/v1/r/", "/v1/r/assets/a.js", "/v1/r/deep/x.txt", "/v1/r/deep/none", "/v1/r/none", "/docs/")] + [("GET", "/admin?q=1", H), ("POST", "/admin/index.html")])
for label, call in {"no dir": lambda a: a.frontend("/", directory=root / "zz"), "no fallback file": lambda a: a.frontend("/", directory=root / "c", fallback="index.html"), "bad path": lambda a: a.frontend("x", directory=root / "a"), "bad fallback": lambda a: a.frontend("/", directory=root / "a", fallback="z")}.items():
    try: call(App()); out[label] = "ok"
    except Exception as e: out[label] = "error"
os.environ["FASTAPI_ENV"] = "development"
with warnings.catch_warnings(record=True) as w:
    warnings.simplefilter("always"); app = mk(); app.frontend("/", directory=root / "late"); out["dev warns"] = [str(x.message).count("does not exist") for x in w]
(root / "late").mkdir(); (root / "late/index.html").write_text("late"); ask("late after", app, [("GET", "/", H)])
del os.environ["FASTAPI_ENV"]


def ids(app): return sorted(o["operationId"] for p in app.openapi()["paths"].values() for o in p.values())
def uid(r: APIRoute): return f"{r.tags[0] if r.tags else 'none'}-{r.name}-{sorted(r.methods)[0]}-{r.path_format}"
def build(app_kw={}, r_kw={}, inc={}, rt={}):
    app = App(**app_kw); r = APIRouter(prefix="/r", tags=["t"], **r_kw)
    @r.get("/one/{x}", **rt)
    def one(x: int): return x
    @r.post("/two", name="deux", operation_id="fixed")
    def two(): return 2
    app.include_router(r, prefix="/v", **inc)
    @app.get("/plain", tags=["p"])
    def plain(): return 1
    return app
g = lambda tag: lambda r: tag + r.name
out["ids app"] = ids(build({"generate_unique_id_function": uid}))
out["ids router"] = ids(build({"generate_unique_id_function": g("A")}, {"generate_unique_id_function": g("R")}, {"generate_unique_id_function": g("I")}))
out["ids include"] = ids(build({"generate_unique_id_function": g("A")}, {}, {"generate_unique_id_function": g("I")}))
out["ids route"] = ids(build({"generate_unique_id_function": g("A")}, {"generate_unique_id_function": g("R")}, {}, {"generate_unique_id_function": g("X")}))
d = build({"generate_unique_id_function": g("A")}, {"deprecated": True}).openapi()["paths"]; out["deprecated"] = {p: [o.get("deprecated") for o in v.values()] for p, v in d.items()}
out["hidden"] = sorted(build({}, {"include_in_schema": False}).openapi()["paths"]); out["hidden inc"] = sorted(build({}, {}, {"include_in_schema": False}).openapi()["paths"])
print(json.dumps(out))
