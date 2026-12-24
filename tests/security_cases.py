"""Requests for tests/app_security.py: (name, method, path, httpx arguments, status, answer, WWW-Authenticate).
The answer of an error is its `detail`; of a 422 its [(type, loc)]."""
import base64


def auth(value):
    return {"headers": {"Authorization": value}}


def basic(text, encoding="utf-8"):
    return auth("Basic " + base64.b64encode(text.encode(encoding)).decode())


NO = "Not authenticated"
ANN, BOB = auth("Bearer ann"), auth("Bearer bob")
LOGIN = {"username": "ann", "password": "secret"}
CASES = [
    ("login", "POST", "/token", {"data": {**LOGIN, "grant_type": "password", "scope": "me items"}}, 200,
     {"access_token": "ann", "token_type": "bearer", "scopes": ["me", "items"], "client": None}, None),
    ("login: only name and password", "POST", "/token", {"data": LOGIN}, 200,
     {"access_token": "ann", "token_type": "bearer", "scopes": [], "client": None}, None),
    ("login: as Swagger UI sends it", "POST", "/token", {"data": {**LOGIN, "grant_type": "password", "scope": "", "client_id": "", "client_secret": ""}},
     200, {"access_token": "ann", "token_type": "bearer", "scopes": [], "client": None}, None),
    ("login: wrong password", "POST", "/token", {"data": {**LOGIN, "password": "x"}}, 400, "Incorrect username or password", None),
    ("login: missing password", "POST", "/token", {"data": {"username": "ann"}}, 422, [("missing", ["body", "password"])], None),
    ("strict login", "POST", "/token/strict", {"data": {**LOGIN, "grant_type": "password"}}, 200, {"grant": "password"}, None),
    ("strict login: no grant_type", "POST", "/token/strict", {"data": LOGIN}, 422, [("missing", ["body", "grant_type"])], None),
    ("oauth2", "GET", "/plain", ANN, 200, {"token": "ann"}, None),
    ("oauth2: lower case, extra spaces", "GET", "/plain", auth("bearer   ann"), 200, {"token": "ann"}, None),
    ("oauth2: no header", "GET", "/plain", {}, 401, NO, "Bearer"),
    ("oauth2: another scheme", "GET", "/plain", basic("ann:x"), 401, NO, "Bearer"),
    ("scopes: from a Security() inside", "GET", "/me", ANN, 200, {"name": "ann", "asked": ["me"]}, None),
    ("scopes: outer ones first", "GET", "/items", ANN, 200, {"name": "ann", "asked": ["items", "me"]}, None),
    ("scopes: not allowed", "GET", "/items", BOB, 403, "needs items", None),
    ("scopes: bad token", "GET", "/items", auth("Bearer eve"), 401, "Bad token", 'Bearer scope="items me"'),
    ("scopes: no token", "GET", "/items", {}, 401, NO, "Bearer"),
    ("scopes: one function, other scopes", "GET", "/two", ANN, 200, [["me"], ["items"], []], None),
    ("scopes: one of two refused", "GET", "/two", BOB, 403, "needs items", None),
    ("scopes: same scopes run once", "GET", "/once", {}, 200, [0, 1], None),
    ("bearer", "GET", "/bearer", ANN, 200, {"scheme": "Bearer", "token": "ann"}, None),
    ("bearer: no header", "GET", "/bearer", {}, 401, NO, "Bearer"),
    ("bearer: no token", "GET", "/bearer", auth("Bearer"), 401, NO, "Bearer"),
    ("bearer: another scheme", "GET", "/bearer", basic("a:b"), 401, NO, "Bearer"),
    ("auto_error=False", "GET", "/maybe", {}, 200, None, None),
    ("auto_error=False, sent", "GET", "/maybe", ANN, 200, "ann", None),
    ("basic", "GET", "/basic", basic("ann:a:b"), 200, ["ann", "a:b"], None),
    ("basic: no header", "GET", "/basic", {}, 401, NO, "Basic"),
    ("basic: not base64", "GET", "/basic", auth("Basic ???"), 401, NO, "Basic"),
    ("basic: no colon", "GET", "/basic", basic("ann"), 401, NO, "Basic"),
    ("basic: realm, broken, auto_error=False", "GET", "/basic/realm", basic("ann"), 401, NO, 'Basic realm="shop"'),
    ("basic: realm, auto_error=False", "GET", "/basic/realm", {}, 200, None, None),
    ("digest", "GET", "/digest", auth("Digest abc"), 200, "abc", None),
    ("digest: another scheme", "GET", "/digest", ANN, 401, NO, "Digest"),
    ("http scheme", "GET", "/http", auth("Token abc"), 200, ["Token", "abc"], None),
    ("http scheme: no header", "GET", "/http", {}, 401, NO, "Token"),
    ("key in query", "GET", "/key/query?api_key=k", {}, 200, "k", None),
    ("key in query: none", "GET", "/key/query?api_key=", {}, 401, NO, "APIKey"),
    ("key in header", "GET", "/key/header", {"headers": {"x-api-key": "k"}}, 200, "k", None),
    ("key in header: none", "GET", "/key/header", {}, 401, NO, "APIKey"),
    ("key in cookie", "GET", "/key/cookie", {"headers": {"Cookie": "a=1; session=k"}}, 200, "k", None),
    ("key in cookie: none", "GET", "/key/cookie", {}, 200, None, None),
    ("OAuth2 base", "GET", "/oauth2", ANN, 200, "Bearer ann", None),
    ("authorization code", "GET", "/code", ANN, 200, "ann", None),
    ("authorization code: none", "GET", "/code", {}, 401, NO, "Bearer"),
    ("openid", "GET", "/openid", ANN, 200, "Bearer ann", None),
    ("openid: none", "GET", "/openid", {}, 401, NO, "Bearer"),
    ("subclass", "GET", "/subclass", auth("Bearer 12345"), 200, "12345", None),
    ("subclass: its own check", "GET", "/subclass", ANN, 403, "short", None),
    ("subclass: super() refuses", "GET", "/subclass", {}, 401, NO, "Bearer"),
    ("subclass: own error", "GET", "/own_error", {}, 418, "no tea", None),
    ("router dependencies", "GET", "/admin/stats", ANN, 200, "ok", None),
    ("router dependencies: refused", "GET", "/admin/stats", BOB, 403, "needs items", None),
    ("a parameter called request", "POST", "/named_request", {**ANN, "json": {"a": 1}}, 200, [{"a": 1}, "ann"], None),
    ("def handler runs in a thread", "GET", "/thread", ANN, 200, True, None),
]


def answer(r):
    if r.headers["content-type"].startswith("text/plain"):  # salama sends a returned str as text
        return r.text
    body = r.json()
    if r.status_code == 422:
        return [(e["type"], e["loc"]) for e in body["detail"]]
    return body if r.status_code == 200 else body["detail"]


def openapi_security(spec):
    """The parts of an OpenAPI document that make the Authorize button."""
    ops = {f"{m} {p}": op.get("security") for p, ms in spec["paths"].items() for m, op in ms.items()}
    return spec["components"]["securitySchemes"], ops


def failures(client):
    out = []
    for name, method, path, kw, status, expected, challenge in CASES:
        r = client.request(method, path, **kw)
        got = (r.status_code, answer(r), r.headers.get("www-authenticate"))
        out.append((name, got, (status, expected, challenge)))
    return out
