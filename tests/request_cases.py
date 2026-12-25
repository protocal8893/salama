"""Requests for tests/app_request.py: (name, path, headers, the answer's body, x-seen). HOST: the server's own host:port."""
XFF, PROTO = "X-Forwarded-For", "X-Forwarded-Proto"


def url(u, scheme, netloc, path, query="", **more):
    name, _, port = netloc.partition(":")
    return {"url": u, "parts": [scheme, netloc, name, int(port) if port else None, path, query, scheme == "https"],
            "base": f"{scheme}://{netloc}/", **more}


def cases(HOST):
    port = HOST.split(":")[1]
    who = {"port": True, "same": True, "scheme": "http"}
    return [
        ("state: middleware, dependency and handler share it", "/state", {"X-User": "ann"},
         {"user": "ann", "greeting": "hi", "missing": "AttributeError"}, "/state,handler"),
        ("state: new for every request", "/fresh", {}, False, "/fresh"),
        ("state: new for every request (2)", "/fresh", {}, False, "/fresh"),
        ("url", "/url/x?a=1&b=2&a=3", {}, url(
            f"http://{HOST}/url/x?a=1&b=2&a=3", "http", HOST, "/url/x", "a=1&b=2&a=3",
            next=f"http://{HOST}/url/x?a=1&b=2&a=3&page=2", without=f"http://{HOST}/url/x?b=2", only=f"http://{HOST}/url/x?q=x+y",
            https=f"https://127.0.0.1/url/x?a=1&b=2&a=3", host=f"http://other.test:{port}/p?a=1&b=2&a=3"), "/url/x"),
        ("url: page replaced", "/url/x?page=1&b=", {"Host": "shop.test"}, url(
            "http://shop.test/url/x?page=1&b=", "http", "shop.test", "/url/x", "page=1&b=",
            next="http://shop.test/url/x?b=&page=2", without="http://shop.test/url/x?page=1&b=",
            only="http://shop.test/url/x?q=x+y", https="https://shop.test/url/x?page=1&b=", host="http://other.test/p?page=1&b="), "/url/x"),
        ("url: behind an https proxy", "/url/x", {"Host": "shop.test", PROTO: "https"}, url(
            "https://shop.test/url/x", "https", "shop.test", "/url/x",
            next="https://shop.test/url/x?page=2", without="https://shop.test/url/x", only="https://shop.test/url/x?q=x+y",
            https="https://shop.test/url/x", host="https://other.test/p"), "/url/x"),
        ("url: nonsense in Host", "/url/x", {"Host": "a/b@c"}, url(
            f"http://{HOST}/url/x", "http", HOST, "/url/x",
            next=f"http://{HOST}/url/x?page=2", without=f"http://{HOST}/url/x", only=f"http://{HOST}/url/x?q=x+y",
            https="https://127.0.0.1/url/x", host=f"http://other.test:{port}/p"), "/url/x"),
        ("client", "/client", {}, {**who, "host": "127.0.0.1"}, "/client"),
        ("client: behind a proxy", "/client", {XFF: "1.2.3.4", PROTO: "https"},
         {**who, "host": "1.2.3.4", "port": False, "scheme": "https"}, "/client"),
        ("client: made-up addresses in front", "/client", {XFF: "6.6.6.6, 1.2.3.4"}, {**who, "host": "1.2.3.4", "port": False}, "/client"),
        ("client: nonsense in the proto header", "/client", {PROTO: "javascript"}, {**who, "host": "127.0.0.1"}, "/client"),
        ("app and app.state", "/app", {}, {"same": True, "title": "shop", "count": 1}, "/app"),
        ("app.state is shared by requests", "/app", {}, {"same": True, "title": "shop", "count": 2}, "/app"),
        ("dependency with a request", "/dep", {}, "127.0.0.1!", "/dep"),
    ]


def results(host):
    import http.client
    import json
    out = []
    for name, path, headers, body, seen in cases(host):
        c = http.client.HTTPConnection(host, timeout=20)
        c.request("GET", path, headers=headers)
        r = c.getresponse()
        text = r.read().decode()
        try:
            got = json.loads(text)
        except ValueError:
            got = text
        c.close()
        out.append((name, (got, r.headers.get("x-seen")), (body, seen)))
    return out
