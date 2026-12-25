"""The app's own tests, as a user would write them: python check.py -> JSON {name: result}"""
import json
import os
import re
import tempfile
import traceback

from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient
from shop.config import Settings
from shop.main import create_app
from shop.routers.auth import OUTBOX

R = {}
db = os.path.join(tempfile.mkdtemp(), "t.db")
app = create_app(Settings(database=db, page_size=2))
V = "/api/v1"


def show(r, *headers):
    try:
        body = r.json()
    except ValueError:
        body = r.text
    text = json.dumps(body, sort_keys=True)
    text = re.sub(r'\d{4}-\d\d-\d\dT[\d:.]+(Z|\+00:00)', "TIME", text)
    return [r.status_code, json.loads(text), {h: r.headers.get(h) for h in headers}]


def t(name):
    def deco(fn):
        try:
            R[name] = fn()
        except Exception as e:
            R[name] = f"CRASH {type(e).__name__}: {e} @ {traceback.extract_tb(e.__traceback__)[-1].name}"
    return deco


with TestClient(app, raise_server_exceptions=False) as c:
    def login(email, scope):
        r = c.post(V + "/auth/token", data={"username": email, "password": "password1", "scope": scope})
        return {"Authorization": "Bearer " + r.json()["access_token"]}

    def user(email, **kw):
        return {"email": email, "name": "Ann", "password": "password1", "password_again": "password1", **kw}

    t("health")(lambda: show(c.get("/health", headers={"X-Request-ID": "r1"}), "x-request-id"))
    t("process time header")(lambda: "x-process-time" in c.get("/health").headers)
    t("home redirects")(lambda: show(c.get("/", follow_redirects=False), "location"))
    t("robots")(lambda: show(c.get("/robots.txt"), "content-type"))
    t("html")(lambda: show(c.get("/hello/Bob"), "content-type"))
    t("static")(lambda: show(c.get("/static/app.css"), "content-type"))
    t("404")(lambda: show(c.get("/nope")))
    t("405")(lambda: show(c.delete("/health"), "allow"))
    t("500")(lambda: show(c.get("/boom")))
    t("global dependency")(lambda: show(c.get("/health", headers={"X-API-Version": "0"})))
    t("register")(lambda: show(c.post(V + "/auth/register", json=user("ann@x.test"))))
    t("background task")(lambda: OUTBOX[:])
    t("register again")(lambda: show(c.post(V + "/auth/register", json=user("ann@x.test"))))
    t("register invalid")(lambda: show(c.post(V + "/auth/register", json=user("ann", name=""))))
    t("register mismatch")(lambda: show(c.post(V + "/auth/register", json=user("b@x.test", password_again="x"))))
    t("register admin")(lambda: show(c.post(V + "/auth/register", json=user("admin@x.test"))))
    t("login wrong")(lambda: show(c.post(V + "/auth/token", data={"username": "ann@x.test", "password": "no"})))
    t("login cookie")(lambda: re.sub("session=[^;]+", "session=X", c.post(V + "/auth/token", data={"username": "ann@x.test", "password": "password1"}).headers["set-cookie"]))
    ann, boss = login("ann@x.test", "orders admin"), login("admin@x.test", "orders admin")
    t("me")(lambda: show(c.get(V + "/auth/me", headers=ann)))
    t("me anonymous")(lambda: show(c.get(V + "/auth/me"), "www-authenticate"))
    t("me bad token")(lambda: show(c.get(V + "/auth/me", headers={"Authorization": "Bearer a.b"}), "www-authenticate"))
    t("logout")(lambda: show(c.post(V + "/auth/logout")))
    P = V + "/products"
    new = {"name": " chess set ", "price": "19.90", "stock": 5, "category": "games", "tags": ["wood", "wood", "gift"]}
    t("create forbidden")(lambda: show(c.post(P, json=new, headers=ann), "www-authenticate"))
    t("create")(lambda: show(c.post(P, json=new, headers=boss), "location"))
    t("create invalid")(lambda: show(c.post(P, json={**new, "price": -1, "category": "cars"}, headers=boss)))
    t("create bad json")(lambda: show(c.post(P, content="{", headers={**boss, "content-type": "application/json"})))
    for i, (n, p, cat) in enumerate([("dune", 8, "books"), ("kite", 12.5, "toys"), ("go board", 30, "games")]):
        c.post(P, json={"name": n, "price": p, "category": cat, "stock": i, "tags": ["gift"] if i else []}, headers=boss)
    t("list")(lambda: show(c.get(P)))
    t("list slash")(lambda: show(c.get(P + "/?limit=1&sort=-price")))
    t("list next")(lambda: show(c.get(c.get(P + "?limit=2").json()["next"])))
    t("list filtered")(lambda: show(c.get(P, params={"tag": ["gift", "wood"], "category": "games", "q": "chess"})))
    t("list invalid")(lambda: show(c.get(P + "?limit=0&sort=x&category=z")))
    t("query model")(lambda: show(c.get(P + "/search?q=a&tag=x&tag=y&min_price=1.5")))
    t("query model extra")(lambda: show(c.get(P + "/search?nope=1")))
    t("read")(lambda: show(c.get(P + "/1"), "cache-control"))
    t("read missing")(lambda: show(c.get(P + "/99")))
    t("read invalid")(lambda: show(c.get(P + "/0")))
    t("patch")(lambda: show(c.patch(P + "/1", json={"stock": 7}, headers=boss)))
    t("upload")(lambda: show(c.put(P + "/1/image", files={"image": ("a.png", b"\x89PNG123", "image/png")}, data={"alt": "a set"}, headers=boss)))
    t("upload wrong type")(lambda: show(c.put(P + "/1/image", files={"image": ("a.txt", b"x", "text/plain")}, headers=boss)))
    t("image")(lambda: [(r := c.get(c.get(P + "/1").json()["imageUrl"])).headers["content-type"], len(r.content)])
    t("csv")(lambda: show(c.get(P + "/export.csv", headers=ann), "content-type", "content-disposition"))
    O = V + "/orders"
    order = {"lines": [{"product_id": 1, "quantity": 2}], "payment": {"method": "card", "last4": "1234"}}
    t("order")(lambda: show(c.post(O, json=order, headers=ann)))
    t("order out of stock")(lambda: show(c.post(O, json={**order, "lines": [{"product_id": 1, "quantity": 1}, {"product_id": 2, "quantity": 9}]}, headers=ann)))
    t("rolled back")(lambda: c.get(P + "/1").json()["stock"])
    t("order bad payment")(lambda: show(c.post(O, json={**order, "payment": {"method": "cash"}}, headers=ann)))
    t("orders")(lambda: show(c.get(O, headers=ann)))
    t("orders by status")(lambda: show(c.get(O + "?status=sent", headers=ann)))
    t("orders since")(lambda: show(c.get(O, params={"since": "2100-01-01T00:00:00Z"}, headers=ann)))
    t("set status")(lambda: show(c.post(O + "/1/status", json={"value": "sent"}, headers=boss)))
    t("set status invalid")(lambda: show(c.post(O + "/1/status", json={"value": "lost"}, headers=boss)))

    @t("feed")
    def _():
        with c.websocket_connect(O + "/feed?token=" + ann["Authorization"][7:]) as ws:
            ws.send_text("hi")
            first = ws.receive_text()
            c.post(O, json=order, headers=ann)
            return [first, ws.receive_json()]

    @t("feed refused")
    def _():
        try:
            with c.websocket_connect(O + "/feed"):
                return "open"
        except WebSocketDisconnect as e:
            return [e.code, e.reason]
    t("delete")(lambda: show(c.delete(P + "/2", headers=boss)))
    t("cors")(lambda: show(c.get("/health", headers={"Origin": "https://shop.test", "X-Request-ID": "z"}), "access-control-allow-origin", "access-control-allow-credentials", "access-control-expose-headers"))
    t("preflight")(lambda: c.options(P, headers={"Origin": "https://shop.test", "Access-Control-Request-Method": "PATCH"}).status_code)

    @t("openapi")
    def _():
        d = c.get("/openapi.json").json()
        return {"info": d["info"], "servers": d.get("servers"), "paths": {p: {m: sorted(o["responses"]) for m, o in v.items()} for p, v in sorted(d["paths"].items())},
                "schemas": sorted(d["components"]["schemas"])}
    t("raw request")(lambda: show(c.post("/echo?a=1&a=2&b=x+y", json={"k": [1]})))
    t("raw request list")(lambda: show(c.post("/echo", json=[1, 2])))
    t("raw request bad")(lambda: show(c.post("/echo", content='{"a": x}', headers={"content-type": "application/json"})))
    t("raw response")(lambda: [(r := c.get("/raw")).content.hex(), r.headers["content-type"], r.headers["x-two"]])
    t("empty response")(lambda: [(r := c.get("/accepted")).status_code, r.content.hex()])
    t("stream")(lambda: show(c.get("/feedlines"), "content-type"))
    t("docs")(lambda: c.get("/docs").status_code)
print(json.dumps(R, ensure_ascii=False))
