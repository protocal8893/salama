"""Requests for tests/app_routes.py. What FastAPI answered is in routes_expected.json."""
OK, NO = {"x-token": "secret"}, {}
TEA, BAD = {"name": "tea"}, {"name": "t"}
CASES = [
    # (name, method, path, headers, json body)
    *[(f"guard {kind}: {what}", "POST", f"/guard/{kind}", headers, body) for kind in ("sync", "async", "session")
      for what, headers, body in (("good", OK, TEA), ("no login, bad body", NO, BAD), ("no login, no body", NO, None),
                                  ("no login, good body", NO, TEA), ("bad body", OK, BAD), ("no body", OK, None))],
    ("guard route: good", "PUT", "/guard/route/5?q=1&q=2", OK, None),
    ("guard route: no login, bad path", "PUT", "/guard/route/x", NO, None),
    ("guard route: bad path and query", "PUT", "/guard/route/x?q=1&q=b", OK, None),
    ("guard page: good", "GET", "/guard/page?limit=7", OK, None),
    ("guard page: bad query of another dependency, no login", "GET", "/guard/page?limit=700", NO, None),
    ("guard page: bad query of another dependency", "GET", "/guard/page?limit=700", OK, None),
    ("guard nested: bad", "GET", "/guard/nested?n=a", OK, None),
    ("guard nested: bad inside", "GET", "/guard/nested?n=1&limit=a", OK, None),
    ("guard nested: no login", "GET", "/guard/nested?n=a", NO, None),
    ("guard pattern: no login", "POST", "/guard/pattern", NO, {"code": "A1"}),
    ("guard pattern: bad", "POST", "/guard/pattern", OK, {"code": "A1"}),
    ("guard pattern: good", "POST", "/guard/pattern", OK, {"code": "abc"}),
    ("guard pattern in the query: no login", "GET", "/guard/pattern?code=A1", NO, None),
    ("guard pattern in the query: bad", "GET", "/guard/pattern?code=A1", OK, None),
    ("guard background: no login", "GET", "/guard/background?n=x", NO, None),
    ("guard background: bad", "GET", "/guard/background?n=x", OK, None),
    ("names: two defaults", "GET", "/names", NO, None),
    ("names: sent", "GET", "/names?limit=7", NO, None),
    ("names: bad for both", "GET", "/names?limit=a", NO, None),
    ("names: two types", "GET", "/names/types?limit=7", NO, None),
    ("names: two types, no value", "GET", "/names/types", NO, None),
    ("names: two types, wrong for one", "GET", "/names/types?limit=abc", NO, None),
    ("names: request is a body here", "POST", "/names/request", NO, {"request": TEA, "item": {"name": "milk"}}),
    ("names: path of two types", "GET", "/names/path/7", NO, None),
    ("names: path, wrong for one", "GET", "/names/path/0", NO, None),
    ("names: tasks and response", "GET", "/names/tasks", NO, None),
    ("route_class: dict", "GET", "/outside/v1/stamped/dict?n=4", NO, None),
    ("route_class: bad input", "GET", "/outside/v1/stamped/dict?n=x", NO, None),
    ("route_class: response_model, status, cookie", "GET", "/outside/v1/stamped/model", NO, None),
    ("route_class: dependency", "POST", "/outside/v1/stamped/item", OK, TEA),
    ("route_class: no login, bad body", "POST", "/outside/v1/stamped/item", NO, BAD),
    ("route_class: bad body", "POST", "/outside/v1/stamped/item", OK, BAD),
    ("route_class: error", "GET", "/outside/v1/stamped/error", NO, None),
    ("route_class: left alone", "GET", "/outside/v1/stamped/plain", NO, None),
    ("route_class: stream", "GET", "/outside/v1/stamped/stream", NO, None),
    ("views: list", "GET", "/v2/shop?limit=2&currency=EUR", OK, None),
    ("views: no login", "GET", "/v2/shop?limit=x", NO, None),
    ("views: add", "POST", "/v2/shop/7", OK, TEA),
    ("views: added later", "GET", "/v2/shop/later/on", NO, None),
    ("routes: removed", "GET", "/gone", NO, None),
    ("routes: kept", "GET", "/kept", NO, None),
    ("routes: add_api_route", "PUT", "/added", NO, None),
    ("yield: lines", "GET", "/yield/lines", NO, None),
    ("yield: nothing", "GET", "/yield/lines?n=0", NO, None),
    ("yield: items, dependency open", "GET", "/yield/items", NO, None),
    ("yield: events", "GET", "/yield/events", OK, None),
    ("yield: events, no login", "GET", "/yield/events", NO, None),
    ("yield: events of a model, sync", "POST", "/yield/events", NO, {"name": "tea", "price": 2}),
    ("yield: events, bad body", "POST", "/yield/events", NO, BAD),
    ("yield: headers, status, tasks", "GET", "/yield/headers", NO, None),
    ("yield: raw", "GET", "/yield/raw", NO, None),
    ("yield: bad input", "GET", "/yield/error?n=x", NO, None),
]
HEADERS = ("x-dep", "x-route", "x-length", "x-model", "x-own", "set-cookie", "cache-control", "x-accel-buffering")


def ask(client, method, path, headers, body) -> list:
    """[status, content type, answer, headers, what ran]"""
    r = client.request(method, path, headers=headers, json=body)
    kind = r.headers.get("content-type", "").split(";")[0]
    if kind != "application/json":
        answer = r.text
    elif r.status_code == 422:
        answer = [[e["type"], e["loc"]] for e in r.json()["detail"]]
    else:
        answer = r.json()
    return [r.status_code, kind, answer, {h: r.headers[h].lower() for h in HEADERS if h in r.headers}, client.get("/log").json()]


def openapi(spec) -> dict:
    """Of every operation: its parameters, tags and answers."""
    return {f"{m} {p}": [sorted([x["name"], x["in"]] for x in o.get("parameters", ())), o.get("tags"),
                         {c: {t: sorted(v) for t, v in x.get("content", {}).items()} for c, x in o["responses"].items()}]
            for p, ops in spec["paths"].items() for m, o in ops.items()}


def contexts(module) -> dict:
    """Which routes ask for a login."""
    def asks(dependant) -> bool:
        return any(d.call is module.login or asks(d) for d in dependant.dependencies)
    return {f"{m} {r.path}": asks(r.dependant) for r in module.iter_route_contexts(module.app.routes)
            if isinstance(r.route, module.APIRoute) for m in sorted(r.methods)}
