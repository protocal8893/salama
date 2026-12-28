import json
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from blog.main import app

out = {}
with TestClient(app, raise_server_exceptions=False) as c:
    base = str(c.base_url).rstrip("/")

    def t(name, method, path, *headers, **kw):
        try:
            r = c.request(method, path, follow_redirects=kw.pop("follow", False), **kw)
            try:
                body = r.json()
            except ValueError:
                body = r.text.replace("\r\n", "\n")
            out[name] = [r.status_code, json.loads(json.dumps(body).replace(base, "http://testserver")),
                         {h: r.headers.get(h, "").replace(base, "http://testserver") for h in ("content-type", *headers)}]
            return r
        except Exception:
            out[name] = traceback.format_exc()[-400:]

    t("empty index", "GET", "/", "set-cookie")
    t("register", "POST", "/api/users", json={"username": "ann", "password": "pw"})
    t("register two", "POST", "/api/users", json={"username": "bob", "password": "pw"})
    t("duplicate", "POST", "/api/users", json={"username": "ann", "password": "pw"})
    t("bad name", "POST", "/api/users", json={"username": "ANN", "password": "pw"})
    t("bad login", "POST", "/token", "www-authenticate", data={"username": "ann", "password": "no"})
    tokens = {n: {"Authorization": "Bearer " + c.post("/token", data={"username": n, "password": "pw"}).json().get("access_token", "none")} for n in ("ann", "bob")}
    t("me", "GET", "/api/me", headers=tokens["ann"])
    t("no token", "GET", "/api/me", "www-authenticate")
    t("bad token", "GET", "/api/me", "www-authenticate", headers={"Authorization": "Bearer x.y.z"})
    t("post", "POST", "/api/posts", headers=tokens["ann"], json={"title": "Hello <b>", "body": "a & b"})
    t("post thai", "POST", "/api/posts", headers=tokens["bob"], json={"title": "สวัสดี"})
    t("post invalid", "POST", "/api/posts", headers=tokens["ann"], json={"title": ""})
    t("list", "GET", "/api/posts?limit=1")
    t("search", "GET", "/api/posts?q=Hello")
    t("limit", "GET", "/api/posts?limit=51")
    t("get", "GET", "/api/posts/1")
    t("get none", "GET", "/api/posts/99")
    t("patch", "PATCH", "/api/posts/1", headers=tokens["ann"], json={"body": "new"})
    t("patch other", "PATCH", "/api/posts/1", headers=tokens["bob"], json={"body": "new"})
    t("users with posts", "GET", "/api/users")
    t("titles", "GET", "/api/titles")
    t("index", "GET", "/")
    t("page", "GET", "/posts/1?q=<i>")
    t("page none", "GET", "/posts/99", "x-missing")
    t("static", "GET", "/static/site.css")
    t("edit", "POST", "/posts/2/edit", "location", data={"title": "changed"})
    t("edit follow", "POST", "/posts/2/edit", data={"title": "again"}, follow=True)
    t("shout", "GET", "/shout")
    t("rows without a model", "GET", "/api/rows")
    t("lazy relationship", "GET", "/api/lazy/1", "x-lazy")
    t("background", "GET", "/api/background")
    time.sleep(0.3)  # its task runs after the answer: the next one could overtake it
    t("background stream", "GET", "/api/background-stream")
    t("limits", "GET", "/api/limits/c?n=0&tag=a&tag=b")
    time.sleep(0.2)
    t("delete", "DELETE", "/api/posts/2", headers=tokens["bob"])
    t("log", "GET", "/api/log")
    with ThreadPoolExecutor(8) as pool:
        out["at once"] = sorted({r.status_code for r in pool.map(lambda i: c.get("/api/titles" if i % 2 else "/shout"), range(200))})
    d = c.get("/openapi.json").json()
    out["openapi"] = {p: {m: sorted(o["responses"]) for m, o in v.items()} for p, v in sorted(d["paths"].items())}
print(json.dumps(out, ensure_ascii=False))
