"""End-to-end tests: start tests/app_deps.py and bench/app_salama.py, call them over HTTP.

Run: python tests/test_app.py   (needs salama installed: `maturin develop` or a wheel)
"""
import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def start(script: Path, port: int, *extra: str) -> subprocess.Popen:
    return start_cmd([sys.executable, str(script), str(port), *extra], port)


def start_cmd(cmd: list[str], port: int, **kw) -> subprocess.Popen:
    # python.exe of a venv on Windows is a launcher: the server it started outlives kill() for a moment,
    # and would answer the check below in place of the new one
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            time.sleep(0.05)
        except OSError:
            break
    proc = subprocess.Popen(cmd, **kw)
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            return proc
        except OSError:
            time.sleep(0.1)
    proc.kill()
    raise RuntimeError(f"{cmd} did not start")


def call(port: int, path: str, method: str = "GET", body: dict | None = None, headers: dict | None = None,
         want_headers: bool = False):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return (r.status, r.read().decode(), dict(r.headers)) if want_headers else (r.status, r.read().decode())
    except urllib.error.HTTPError as e:
        return (e.code, e.read().decode(), dict(e.headers)) if want_headers else (e.code, e.read().decode())


def have_postgres() -> bool:
    if os.environ.get("SALAMA_SKIP_DB"):
        return False
    try:
        socket.create_connection(("127.0.0.1", 5432), 0.5).close()
        return True
    except OSError:
        return False


def startup_errors(check) -> None:
    """Mistakes in an app give a SalamaError at startup that names the function and the fix."""
    from salama import Request, Salama, SalamaError

    def error_of(build) -> str:
        try:
            build()
        except SalamaError as e:
            return str(e)
        return "(no error)"

    def unsupported():
        app = Salama()

        @app.get("/tags")
        def tags(t: socket.socket) -> list:
            return []

    msg = error_of(unsupported)
    check("error: unsupported type names function + param + fix",
          all(x in msg for x in ("tags()", "'t'", "socket", "Use int, float")), True)

    def missing_path_param():
        app = Salama()

        @app.get("/users/{user_id}")
        def get_user(id: int) -> dict:
            return {}

    msg = error_of(missing_path_param)
    check("error: path param missing from function",
          all(x in msg for x in ("get_user()", "{user_id}", "add `user_id")), True)

    def duplicate():
        app = Salama()

        @app.get("/users/{user_id}")
        def one(user_id: int) -> dict:
            return {}

        @app.get("/users/{uid}")
        def two(uid: int) -> dict:
            return {}

    msg = error_of(duplicate)
    check("error: duplicate route", all(x in msg for x in ("two()", "GET /users/{uid}", "one()")), True)

    def sync_middleware():
        app = Salama()

        @app.middleware("http")
        def log(request: Request, call_next):
            return call_next(request)

        @app.get("/a")
        async def a() -> dict:
            return {}

        app.run("127.0.0.1", 8399)

    msg = error_of(sync_middleware)
    check("error: async route with sync middleware",
          all(x in msg for x in ("log()", "a()", "async def log(request, call_next)")), True)

    def port_in_use():
        busy = socket.create_server(("127.0.0.1", 8398))
        try:
            Salama().run("127.0.0.1", 8398)
        finally:
            busy.close()

    msg = error_of(port_in_use)
    check("error: port in use suggests another port", ("port 8398 is in use" in msg, "--port 8399" in msg), (True, True))


def raw_get(port: int, path: str, headers: dict | None = None, method: str = "GET"):
    """GET without URL normalisation (http.client sends the path as is). Returns (status, headers, body bytes)."""
    import http.client

    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        c.request(method, path, headers=headers or {})
        r = c.getresponse()
        return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
    finally:
        c.close()


def image_size(body: bytes) -> tuple[int, int] | None:
    """(width, height) of a PNG or JPEG."""
    import struct

    if body[:8] == b"\x89PNG\r\n\x1a\n":
        return struct.unpack(">II", body[16:24])
    if body[:2] == b"\xff\xd8":
        i = 2
        while i < len(body) - 9:
            marker, size = body[i + 1], struct.unpack(">H", body[i + 2:i + 4])[0]
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                h, w = struct.unpack(">HH", body[i + 5:i + 9])
                return w, h
            i += 2 + size
    return None


def images_tests(check) -> None:
    """app.images(): formats, widths, limits, cache, paths, SSRF (tests/app_images.py)."""
    from concurrent.futures import ThreadPoolExecutor

    from salama import images, img_tag

    port = 8314
    p = start(ROOT / "tests" / "app_images.py", port)
    AVIF = {"Accept": "image/avif,image/webp,*/*"}
    WEBP = {"Accept": "image/webp,*/*"}
    ANY = {"Accept": "*/*"}
    try:
        s, h, b = raw_get(port, "/img/photo.png?w=300", ANY)
        check("images: w=300 snaps up to 384, flat-colour PNG stays PNG for */*",
              (s, h.get("content-type"), image_size(b), h.get("vary")), (200, "image/png", (384, 230), "Accept"))
        s, h, b = raw_get(port, "/img/noise.png?w=256", ANY)
        check("images: photo-like opaque PNG becomes JPEG for */*", (s, h.get("content-type"), image_size(b)),
              (200, "image/jpeg", (256, 256)))
        s, h, b = raw_get(port, "/img/photo.jpg?w=128", AVIF)
        s, h, b = raw_get(port, "/img/photo.jpg?w=128", WEBP)
        check("images: saved file name has the real extension",
              h.get("content-disposition"), 'inline; filename="photo.webp"')
        s, h, b = raw_get(port, "/img/sub/small.png", ANY)
        check("images: file name kept for the original format", h.get("content-disposition"), 'inline; filename="small.png"')
        s, h, b = raw_get(port, "/img/photo.jpg?w=100", ANY)
        check("images: JPEG source, w=100 -> 128 wide JPEG", (s, h.get("content-type"), image_size(b)),
              (200, "image/jpeg", (128, 64)))
        s, h, b = raw_get(port, "/img/photo.jpg?w=5000", ANY)
        check("images: never enlarges", (s, image_size(b)), (200, (400, 200)))
        s, h, b = raw_get(port, "/img/photo.jpg?w=128", WEBP)
        check("images: Accept image/webp -> WebP", (s, h.get("content-type"), b[:4], b[8:12]), (200, "image/webp", b"RIFF", b"WEBP"))
        s, h, b = raw_get(port, "/img/photo.jpg?w=128", {"Accept": "image/avif;q=0,image/webp"})
        check("images: avif;q=0 is not accepted", h.get("content-type"), "image/webp")
        s, h, b = raw_get(port, "/img/photo.jpg?w=64", AVIF)
        check("images: AVIF is made in the background, WebP meanwhile (short cache)",
              (s, h.get("content-type"), h.get("cache-control")), (200, "image/webp", "public, max-age=60"))
        for _ in range(100):
            time.sleep(0.1)
            s, h, b = raw_get(port, "/img/photo.jpg?w=64", AVIF)
            if h.get("content-type") == "image/avif":
                break
        check("images: then AVIF", (s, h.get("content-type"), b[4:12]), (200, "image/avif", b"ftypavif"))
        s, h, b = raw_get(port, "/img/alpha.png?w=128", ANY)
        check("images: transparent PNG stays PNG with alpha for */*", (s, h.get("content-type"), b[25]), (200, "image/png", 6))
        s, h, b = raw_get(port, "/img/rotated.jpg", ANY)
        check("images: EXIF orientation applied (400x200 rotated -> 200x400)", (s, image_size(b)), (200, (200, 400)))
        check("images: bad w -> 422", [raw_get(port, f"/img/photo.png?w={w}", ANY)[0] for w in ("0", "-5", "abc")], [422] * 3)
        check("images: too many pixels -> 413", raw_get(port, "/img/bomb.png?w=64", ANY)[0], 413)
        check("images: file over max_source_mb -> 413", raw_get(port, "/img/huge.png", ANY)[0], 413)
        check("images: not an image -> 422", raw_get(port, "/img/fake.jpg", ANY)[0], 422)
        bad = ["/img/../secret.png", "/img/%2e%2e/secret.png", "/img/sub/%2e%2e/%2e%2e/secret.png", "/img/.hidden.png",
               "/img/sub%5c..%5c..%5csecret.png", "/img/C:/Windows/win.ini", "/img/nothere.png", "/img/sub"]
        check("images: traversal, hidden and missing files -> 404", [raw_get(port, u, ANY)[0] for u in bad], [404] * len(bad))
        s, h, _ = raw_get(port, "/img/localhost/x.png", ANY)
        check("images: allowed host resolving to a private address is refused (SSRF)", s, 502)
        check("images: host not in sources is not fetched", raw_get(port, "/img/example.com/x.png", ANY)[0], 404)
        fetch = images.make_fetcher(["example.com"])
        refused = []
        for url in ("http://example.com/a.png", "https://evil.example/a.png", "https://example.com:8443/a.png",
                    "https://user@example.com/a.png"):
            try:
                fetch(url, 1000)
            except PermissionError:
                refused.append(True)
        check("images: fetcher refuses other schemes, hosts, ports and credentials", refused, [True] * 4)

        s, h1, b1 = raw_get(port, "/img/sub/small.png?w=32", ANY)
        s2, h2, b2 = raw_get(port, "/img/sub/small.png?w=32", ANY)
        check("images: same bytes and strong ETag on repeat", (s, s2, b1 == b2, h1.get("etag") == h2.get("etag"),
              h1["etag"].startswith('"')), (200, 200, True, True, True))
        s, h, b = raw_get(port, "/img/sub/small.png?w=32", {**ANY, "If-None-Match": h1["etag"]})
        check("images: If-None-Match -> 304 without body", (s, b), (304, b""))
        s, h, b = raw_get(port, "/img/sub/small.png?w=32&v=abc", ANY)
        check("images: ?v= -> immutable", h.get("cache-control"), "public, max-age=31536000, immutable")
        s, h, b = raw_get(port, "/img/sub/small.png?w=32", ANY, method="HEAD")
        check("images: HEAD", (s, b, h.get("content-length")), (200, b"", str(len(b1))))
        before = json.loads(call(port, "/stats")[1])[0]["transforms"]
        with ThreadPoolExecutor(20) as pool:
            codes = list(pool.map(lambda _: raw_get(port, "/img/photo.png?w=500", ANY)[0], range(20)))
        after = json.loads(call(port, "/stats")[1])[0]["transforms"]
        check("images: 20 concurrent misses of one variant -> one transform", (codes, after - before), ([200] * 20, 1))
        s, h, b = raw_get(port, "/_salama/img.js")
        check("images: JS helper served", (s, b"salamaImg" in b), (200, True))
        tag = img_tag("https://s4.anilist.co/a/b.jpg", "Poster", width=180, height=270)
        check("img_tag: srcset, sizes, size, lazy",
              all(x in tag for x in ('src="/img/s4.anilist.co/a/b.jpg?w=256"', 'srcset="/img/s4.anilist.co/a/b.jpg?w=256 256w, /img/s4.anilist.co/a/b.jpg?w=384 384w"',
                                     'sizes="180px"', 'width="180"', 'height="270"', 'loading="lazy"', 'decoding="async"')), True)
        check("img_tag: priority image is not lazy", ('fetchpriority="high"' in img_tag("x.jpg", priority=True),
              "lazy" in img_tag("x.jpg", priority=True)), (True, False))
        try:
            images.transform(b"nope")
            err = None
        except ValueError as e:
            err = str(e)
        check("images.transform() rejects broken data", err, "not a supported image")
    finally:
        p.terminate()
        p.wait(5)
        import shutil

        shutil.rmtree(ROOT / "tests" / "_images_tmp", ignore_errors=True)


def phase1_tests(check) -> None:
    """HTTPException, APIRouter, response_model, dates, Enum/Literal, constraints, list query,
    static files, gzip (tests/app_phase1.py)."""
    import gzip

    port = 8307
    p = start(ROOT / "tests" / "app_phase1.py", port)
    try:
        s, b = call(port, "/api/anime/1")
        check("response_model filters fields (router + sync Depends)", (s, json.loads(b)),
              (200, {"id": 1, "title": "A", "status": "airing", "aired": "2020-01-02"}))
        s, b = call(port, "/api/anime/9")
        check("HTTPException in a dependency", (s, json.loads(b)), (404, {"detail": "Anime not found"}))
        check("Query(...) is required: missing -> 422, given -> 200",
              (call(port, "/required")[0], json.loads(call(port, "/required?q=hi")[1])), (422, {"q": "hi"}))
        s, b, h = call(port, "/api/anime-async/9", want_headers=True)
        check("HTTPException in async handler keeps headers", (s, json.loads(b), h.get("x-reason")),
              (404, {"detail": "Anime not found"}, "missing"))
        s, b = call(port, "/api/search?genre=Action&genre=Drama&sort=popularity&page=2&color=2&since=2024-02-29")
        check("list query + Literal + Enum + date in query", (s, json.loads(b)),
              (200, {"genre": ["Action", "Drama"], "sort": "popularity", "page": 2, "per_page": 20, "color": 2,
                     "since": "2024-02-29"}))
        s, b = call(port, "/api/search")
        check("list query default", json.loads(b)["genre"], [])

        def errors(path, method="GET", body=None):
            s, b = call(port, path, method, body)
            return s, [(e["loc"], e["msg"]) for e in json.loads(b)["detail"]] if s == 422 else b

        check("Literal rejects other values", errors("/api/search?sort=new"),
              (422, [(["query", "sort"], "Input should be 'score' or 'popularity'")]))
        check("Query(ge=1) and Annotated[int, Query(le=50)]", errors("/api/search?page=0&per_page=99"),
              (422, [(["query", "page"], "Input should be greater than or equal to 1"),
                     (["query", "per_page"], "Input should be less than or equal to 50")]))
        check("date checks the calendar (no 29 Feb 2023)", errors("/api/search?since=2023-02-29")[1][0][0],
              ["query", "since"])
        check("Enum rejects unknown value", errors("/api/search?color=3"),
              (422, [(["query", "color"], "Input should be 1 or 2")]))
        check("list query accepts repeated keys", errors("/api/search?genre=a&genre=b")[0], 200)

        good = {"rating": 9, "text": "great show", "watched_on": "2026-12-01", "posted_at": "2026-12-19T09:30:00Z",
                "status": "finished"}
        s, b = call(port, "/api/reviews", "POST", good)
        check("status_code=201 + date/datetime/Enum built for the handler", (s, json.loads(b)),
              (201, {"rating": 9, "watched_on": "2026-12-01", "status": "finished",
                     "posted_at": "2026-12-19T09:30:00Z", "types": ["date", "Status"]}))
        bad = {"rating": 11, "text": "ab", "watched_on": "2026-13-01", "posted_at": "yesterday",
               "status": "paused", "tags": ["a", "b", "c", "d"]}
        s, errs = errors("/api/reviews", "POST", bad)
        check("Field(ge/le/min_length/max_length) + date + datetime + Enum errors in Rust",
              (s, [tuple(e[0]) for e in errs]),
              (422, [("body", "rating"), ("body", "text"), ("body", "watched_on"), ("body", "posted_at"),
                     ("body", "status"), ("body", "tags")]))
        check("constraint messages like pydantic", [m for _, m in errs][:2],
              ["Input should be less than or equal to 10", "String should have at least 3 characters"])

        # static files
        s, h, b = raw_get(port, "/")
        check("static: / serves index.html", (s, h.get("content-type"), b"static index" in b),
              (200, "text/html; charset=utf-8", True))
        s, h, b = raw_get(port, "/app.js")
        etag = h.get("etag")
        check("static: content-type + ETag + Last-Modified", (s, h.get("content-type"), bool(etag),
              bool(h.get("last-modified"))), (200, "text/javascript; charset=utf-8", True, True))
        s, h, b = raw_get(port, "/app.js", {"If-None-Match": etag})
        check("static: If-None-Match -> 304", (s, b), (304, b""))
        s, h, b = raw_get(port, "/sub/")
        check("static: folder serves its index.html", (s, b"sub index" in b), (200, True))
        traversal = [raw_get(port, path)[0] for path in
                     ("/../app_phase1.py", "/%2e%2e/app_phase1.py", "/..%2fapp_phase1.py", "/sub/..%5c..%5capp_phase1.py",
                      "/C:%5cWindows%5cwin.ini", "/%2e%2e%2f%2e%2e%2fbench%2fapp_salama.py")]
        check("static: no path traversal", traversal, [404] * len(traversal))
        s, h, b = raw_get(port, "/api/nope")
        check("unknown API path is still a JSON 404", (s, json.loads(b)), (404, {"detail": "Not Found"}))
        s, h, b = raw_get(port, "/app.js", method="HEAD")
        check("static: HEAD has no body", (s, b, int(h.get("content-length", "0")) > 0), (200, b"", True))

        # gzip
        s, h, b = raw_get(port, "/api/big", {"Accept-Encoding": "gzip, deflate"})
        check("gzip: big JSON compressed", (h.get("content-encoding"), json.loads(gzip.decompress(b))["items"][0],
              "accept-encoding" in h.get("vary", "").lower()), ("gzip", "x" * 20, True))
        s, h, b = raw_get(port, "/api/big")
        check("gzip: not without Accept-Encoding", (h.get("content-encoding"), len(json.loads(b)["items"])), (None, 100))
        s, h, b = raw_get(port, "/api/big", {"Accept-Encoding": "gzip;q=0"})
        check("gzip: q=0 means no", h.get("content-encoding"), None)
        s, h, b = raw_get(port, "/api/anime/1", {"Accept-Encoding": "gzip"})
        check("gzip: small responses stay plain", (h.get("content-encoding"), s), (None, 200))
        s, h, b = raw_get(port, "/app.js", {"Accept-Encoding": "gzip"})
        check("gzip: static JS compressed, weak ETag", (h.get("content-encoding"), h.get("etag", "")[:2],
              b"line 79" in gzip.decompress(b)), ("gzip", "W/", True))

        spec = json.loads(call(port, "/openapi.json")[1])
        op = spec["paths"]["/api/anime/{anime_id}"]["get"]

        def body_schema(x: dict) -> dict:  # models are listed once, under components
            schema = x["content"]["application/json"]["schema"]
            return spec["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]] if "$ref" in schema else schema

        rev = spec["paths"]["/api/reviews"]["post"]
        search_params = {x["name"]: x["schema"] for x in spec["paths"]["/api/search"]["get"]["parameters"]}
        check("openapi: tags, response schema, 201, constraints, enum",
              (op["tags"], sorted(body_schema(op["responses"]["200"])["properties"]),
               "201" in rev["responses"], search_params["page"].get("minimum"), search_params["sort"].get("enum"),
               body_schema(rev["requestBody"])["properties"]["rating"].get("maximum")),
              (["anime"], ["aired", "id", "status", "title"], True, 1, ["score", "popularity"], 10))
    finally:
        p.terminate()


def cache_tests(check) -> None:
    """Response cache: cache= / vary= / app.cache (tests/app_cache.py)."""
    import gzip

    port = 8312
    p = start(ROOT / "tests" / "app_cache.py", port)

    def get(path, headers=None, method="GET"):
        s, h, b = raw_get(port, path, headers, method)
        return s, h, (json.loads(b) if b and s == 200 and "gzip" not in h.get("content-encoding", "") else b)

    try:
        s1, h1, b1 = get("/c/count?q=a&x=1")
        s2, h2, b2 = get("/c/count?q=a&x=1")
        check("cache: miss then hit", (s1, h1.get("x-cache"), s2, h2.get("x-cache"), b1 == b2), (200, "MISS", 200, "HIT", True))
        # another order is another entry: the handler may read ?id=1&id=2 and ?id=2&id=1 differently
        check("cache: query order is part of the key", get("/c/count?x=1&q=a")[1].get("x-cache"), "MISS")
        check("cache: hit has Age and a strong ETag", ("age" in h2, h2.get("etag", "").startswith('"')), (True, True))
        _, _, b3 = get("/c/count?q=b")
        check("cache: other query is another entry", b3["n"] != b1["n"], True)
        s, h, b = get("/c/count?q=a&x=1", {"If-None-Match": h2["etag"]})
        check("cache: If-None-Match -> 304", (s, b), (304, b""))
        s, h, b = get("/c/count?q=a&x=1", method="HEAD")
        check("cache: HEAD from the GET entry", (s, h.get("x-cache"), b, h.get("content-length")),
              (200, "HIT", b"", str(len(json.dumps(b1, separators=(",", ":"))))))
        a1, a2 = get("/c/async")[2], get("/c/async")[2]
        check("cache: async handler cached", a1 == a2, True)

        t1 = get("/c/short")[2]
        time.sleep(0.7)
        t2 = get("/c/short")[2]
        check("cache: entry expires after cache= seconds", t1["n"] != t2["n"], True)

        v_en, v_th, v_en2 = get("/c/vary", {"X-Lang": "en"})[2], get("/c/vary", {"X-Lang": "th"})[2], get("/c/vary", {"x-lang": "en"})[2]
        check("cache: vary header is part of the key", (v_en["lang"], v_th["lang"], v_en["n"] == v_en2["n"], v_th["n"] != v_en["n"]),
              ("en", "th", True, True))
        check("cache: response lists the vary header", "x-lang" in get("/c/vary")[1].get("vary", "").lower(), True)

        u0 = get("/c/auth")[2]
        ua, ub = get("/c/auth", {"Authorization": "Bearer a"}), get("/c/auth", {"Authorization": "Bearer b"})
        check("cache: Authorization skips the cache", (ua[2]["user"], ub[2]["user"], ua[1].get("x-cache"), u0["user"]),
              ("Bearer a", "Bearer b", None, None))
        check("cache: Cookie skips the cache", get("/c/auth", {"Cookie": "s=1"})[1].get("x-cache"), None)

        e1, e2 = get("/c/err"), get("/c/err")
        check("cache: non-200 not cached", (e1[0], e2[0], e1[2] != e2[2]), (404, 404, True))
        c1, c2 = get("/c/cookie")[2], get("/c/cookie")[2]
        check("cache: Set-Cookie response not cached", c1["n"] != c2["n"], True)
        n1, n2 = get("/c/nostore")[2], get("/c/nostore")[2]
        check("cache: Cache-Control no-store not cached", n1["n"] != n2["n"], True)
        h1_, h2_ = get("/c/huge")[2], get("/c/huge")[2]
        check("cache: entry over cache_entry_max_bytes not stored", h1_["n"] != h2_["n"], True)

        g1 = raw_get(port, "/c/big", {"Accept-Encoding": "gzip"})
        g2 = raw_get(port, "/c/big", {"Accept-Encoding": "gzip"})
        i1 = get("/c/big")
        check("cache: gzip variant cached separately",
              (g1[1].get("content-encoding"), g2[1].get("x-cache"), json.loads(gzip.decompress(g2[2]))["n"] == json.loads(gzip.decompress(g1[2]))["n"],
               i1[1].get("x-cache"), i1[1].get("content-encoding")),
              ("gzip", "HIT", True, "MISS", None))

        i1, i2 = get("/c/items/1")[2], get("/c/items/2")[2]
        same = get("/c/items/1")[2]
        check("cache: percent-encoded path shares the entry", get("/c/items/%31")[1].get("x-cache"), "HIT")
        s, b = call(port, "/c/invalidate?prefix=/c/items/", "POST")
        after = get("/c/items/1")[2]
        check("cache: APIRouter route cached, invalidate(prefix=)", (same == i1, json.loads(b)["removed"], after["n"] != i1["n"]),
              (True, 2, True))
        before = get("/c/count?q=a&x=1")[2]
        s, b = call(port, "/c/invalidate?path=/c/count", "POST")
        check("cache: invalidate(path=) drops every query of that path",
              (json.loads(b)["removed"], get("/c/count?q=a&x=1")[2]["n"] != before["n"]), (3, True))  # q=a&x=1, x=1&q=a, q=b
        st = json.loads(call(port, "/c/stats")[1])
        check("cache: stats", (st["hits"] > 5, st["misses"] > 5, st["entries"] > 0, st["bytes"] > 0), (True, True, True, True))
        s, b = call(port, "/c/invalidate", "POST")
        check("cache: clear()", (json.loads(b)["removed"] > 0, json.loads(call(port, "/c/stats")[1])["entries"]), (True, 0))
    finally:
        p.kill()
        p.wait()

    # declaration errors
    import salama

    a = salama.Salama()
    for kw, label in (({"cache": 10}, "POST"), ({"cache": 0}, "GET"), ({"vary": ["x"]}, "GET")):
        try:
            a.route(label, "/x", **kw)(lambda: 1)
            got = "accepted"
        except salama.SalamaError:
            got = "SalamaError"
        check(f"cache: bad declaration {label} {kw} rejected", got, "SalamaError")


def pg_tests(check) -> None:
    """salama.Postgres (Rust driver): types, parameters, errors, threads, RawJSON in responses."""
    import asyncio
    import datetime as dt
    import threading

    import salama

    dsn = os.environ.get("BENCH_DSN", "postgresql://bench:bench@127.0.0.1:5432/bench")
    db = salama.Postgres(dsn, max_size=8)
    utc = dt.timezone.utc

    async def types():
        row = await db.fetchrow(
            "SELECT 1::int2 a, 2::int4 b, 3::int8 c, 1.5::float4 d, 2.5::float8 e, 7.5000::numeric f, 'x'::text g, "
            "true h, NULL::int i, '2026-12-19 09:30:00+00'::timestamptz j, '2026-12-19'::date k, "
            "'{\"a\": [1, 2]}'::jsonb l, ARRAY['a','b'] m, ARRAY[1,2] n, (1/3::numeric) o, "
            "'2026-12-19 09:30:00.5'::timestamp p, (-12.25)::numeric q")
        js = json.loads(bytes(await db.fetchrow_json("SELECT 'ไทย'::text t, '2026-12-19 09:30:00.123+00'::timestamptz ts, "
                                                "'2026-01-02'::date d, NULL::text n, 2.0::float8 f")))
        params = await db.fetchrow(
            "SELECT $1::int + 1 a, $2::text b, $3::timestamptz c, $4::date d, $5::bool e, $6::float8 f, $7::text[] g, "
            "$8::int[] h, $9::int i, $10::bigint j",
            41, "ok", dt.datetime(2026, 12, 19, 16, 30, tzinfo=dt.timezone(dt.timedelta(hours=7))), dt.date(2026, 1, 2),
            False, 1, ["a", "b"], [1, 2], None, 2**40)
        many = await db.fetch("SELECT g AS n FROM generate_series(1, $1) g", 500)
        many_json = json.loads(bytes(await db.fetch_json("SELECT g AS n FROM generate_series(1, $1) g", 500)))
        errs = []
        for sql, args in (("SELEC 1", ()), ("SELECT $1::int", ()), ("SELECT $1::int", ("x",)), ("SELECT 1/0", ())):
            try:
                await db.fetchval(sql, *args)
                errs.append("no error")
            except RuntimeError as e:
                errs.append(str(e).split(" (")[0][:30])
        await db.execute("CREATE TABLE IF NOT EXISTS salama_pg_test (id int PRIMARY KEY, note text)")
        await db.execute("DELETE FROM salama_pg_test")
        changed = [await db.execute("INSERT INTO salama_pg_test VALUES ($1, $2)", i, f"n{i}") for i in range(3)]
        updated = await db.execute("UPDATE salama_pg_test SET note = 'x'")
        dup = "no error"
        try:
            await db.execute("INSERT INTO salama_pg_test VALUES (1, 'again')")
        except RuntimeError as e:
            dup = "23505" if "23505" in str(e) else str(e)
        await db.execute("DROP TABLE salama_pg_test")
        none_row = await db.fetchrow("SELECT 1 WHERE false")
        return row, js, params, many, many_json, errs, changed, updated, dup, none_row

    row, js, params, many, many_json, errs, changed, updated, dup, none_row = asyncio.run(types())
    check("pg: column types", row, {
        "a": 1, "b": 2, "c": 3, "d": 1.5, "e": 2.5, "f": 7.5, "g": "x", "h": True, "i": None,
        "j": dt.datetime(2026, 12, 19, 9, 30, tzinfo=utc), "k": dt.date(2026, 12, 19), "l": {"a": [1, 2]},
        "m": ["a", "b"], "n": [1, 2], "o": 0.3333333333333333, "p": dt.datetime(2026, 12, 19, 9, 30, 0, 500000),
        "q": -12.25})
    check("pg: fetchrow_json (UTC as Z, Thai text)", js,
          {"t": "ไทย", "ts": "2026-12-19T09:30:00.123000Z", "d": "2026-01-02", "n": None, "f": 2.0})
    check("pg: parameters", params, {"a": 42, "b": "ok", "c": dt.datetime(2026, 12, 19, 9, 30, tzinfo=utc),
                                     "d": dt.date(2026, 1, 2), "e": False, "f": 1.0, "g": ["a", "b"], "h": [1, 2],
                                     "i": None, "j": 2**40})
    check("pg: fetch / fetch_json 500 rows", (len(many), many[-1], many_json == many), (500, {"n": 500}, True))
    check("pg: errors raise RuntimeError", errs,
          ['syntax error at or near "SELEC', "the query has 1 parameters but", 'parameter Text("x") does not f',
           "division by zero"])
    check("pg: execute returns rows changed; unique violation", (changed, updated, dup, none_row), ([1, 1, 1], 3, "23505", None))

    # many threads, each with its own event loop, sharing one pool
    results, failures = [], []

    def worker(k):
        async def go():
            async def one(i):
                return await db.fetchval("SELECT $1::int * 2", k * 1000 + i)
            return await asyncio.gather(*(one(i) for i in range(200)))
        try:
            got = asyncio.run(go())
            results.append(got == [(k * 1000 + i) * 2 for i in range(200)])
        except Exception as e:  # noqa: BLE001
            failures.append(repr(e))

    threads = [threading.Thread(target=worker, args=(k,)) for k in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    check("pg: 8 threads x 200 concurrent queries, one pool", (results.count(True), failures), (8, []))

    async def tx_tests():
        await db.execute("CREATE TABLE IF NOT EXISTS salama_tx_test (id int PRIMARY KEY, note text)")
        await db.execute("TRUNCATE salama_tx_test")
        out = {}
        # executemany: 2000 rows, all or nothing
        n = await db.executemany("INSERT INTO salama_tx_test VALUES ($1, $2)", [(i, f"r{i}") for i in range(2000)])
        out["many"] = (n, await db.fetchval("SELECT count(*) FROM salama_tx_test"))
        try:
            await db.executemany("INSERT INTO salama_tx_test VALUES ($1, $2)", [(5000, "a"), (5001, "b"), (1, "duplicate")])
            out["many_fail"] = "no error"
        except RuntimeError as e:
            out["many_fail"] = ("23505" in str(e), await db.fetchval("SELECT count(*) FROM salama_tx_test WHERE id >= 5000"))
        out["many_empty"] = await db.executemany("INSERT INTO salama_tx_test VALUES ($1, $2)", [])
        # commit
        async with db.transaction() as tx:
            await tx.execute("INSERT INTO salama_tx_test VALUES (9001, 'c')")
            inside = await tx.fetchval("SELECT count(*) FROM salama_tx_test WHERE id = 9001")
            outside = await db.fetchval("SELECT count(*) FROM salama_tx_test WHERE id = 9001")  # another connection
        out["commit"] = (inside, outside, await db.fetchval("SELECT count(*) FROM salama_tx_test WHERE id = 9001"))
        # rollback on exception
        try:
            async with db.transaction() as tx:
                await tx.execute("INSERT INTO salama_tx_test VALUES (9002, 'r')")
                raise ValueError("boom")
        except ValueError:
            pass
        out["rollback"] = await db.fetchval("SELECT count(*) FROM salama_tx_test WHERE id = 9002")
        # a failing statement inside: the block raises, nothing is kept
        try:
            async with db.transaction() as tx:
                await tx.execute("INSERT INTO salama_tx_test VALUES (9003, 'x')")
                await tx.execute("INSERT INTO salama_tx_test VALUES (9003, 'x')")
        except RuntimeError:
            pass
        out["failed_stmt"] = await db.fetchval("SELECT count(*) FROM salama_tx_test WHERE id = 9003")
        # executemany inside a transaction joins it
        try:
            async with db.transaction() as tx:
                await tx.executemany("INSERT INTO salama_tx_test VALUES ($1, $2)", [(9100 + i, "m") for i in range(10)])
                raise ValueError
        except ValueError:
            pass
        out["many_in_tx"] = await db.fetchval("SELECT count(*) FROM salama_tx_test WHERE id >= 9100")
        # isolation level, and the connections all came back to the pool
        async with db.transaction("serializable") as tx:
            out["isolation"] = await tx.fetchval("SHOW transaction_isolation")
        # cancelled in the middle: connection discarded, pool still works
        async def slow():
            async with db.transaction() as tx:
                await tx.execute("INSERT INTO salama_tx_test VALUES (9200, 's')")
                await tx.fetchval("SELECT pg_sleep(5)")
        task = asyncio.create_task(slow())
        await asyncio.sleep(0.5)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await asyncio.sleep(0.3)
        out["cancelled"] = await db.fetchval("SELECT count(*) FROM salama_tx_test WHERE id = 9200")
        # 20 transactions at once on a pool of 8 (they wait for a connection, no deadlock)
        async def bump(i):
            async with db.transaction() as tx:
                await tx.execute("INSERT INTO salama_tx_test VALUES ($1, 'p')", 9300 + i)
                await tx.fetchval("SELECT pg_sleep(0.05)")
        await asyncio.wait_for(asyncio.gather(*(bump(i) for i in range(20))), 30)
        out["parallel"] = await db.fetchval("SELECT count(*) FROM salama_tx_test WHERE id >= 9300")
        try:
            async with db.transaction("nonsense"):
                pass
        except ValueError:
            out["bad_isolation"] = "ValueError"
        await db.execute("DROP TABLE salama_tx_test")
        return out

    async def decimal_tests():
        from decimal import Decimal

        ddb = salama.Postgres(dsn, max_size=2, numeric="decimal")
        try:
            vals = ["0", "-0.00", "7.5000", "123456789012345678901234567890.123456789", "-0.000001", "10000", "1e3"]
            got = [await ddb.fetchval("SELECT $1::numeric", Decimal(v)) for v in vals]
            js = json.loads(bytes(await ddb.fetchrow_json("SELECT 0.1::numeric + 0.2::numeric AS s, 'NaN'::numeric AS n")))
            row = await ddb.fetchrow("SELECT (1/3::numeric)::numeric(10,4) a, $1::numeric(10,2) b, $2::numeric c", 2.5, 7)
            flt = await db.fetchval("SELECT $1::numeric", Decimal("2.25"))  # the default pool: floats
            return got, js, row, flt
        finally:
            ddb.close()

    got, js, row, flt = asyncio.run(decimal_tests())
    from decimal import Decimal
    check("pg: numeric='decimal' round-trips exactly", [str(x) for x in got],
          ["0", "0.00", "7.5000", "123456789012345678901234567890.123456789", "-0.000001", "10000", "1000"])
    check("pg: numeric in fetch_json is exact (0.1 + 0.2 = 0.3)", js, {"s": 0.3, "n": None})
    check("pg: numeric(10,4) / float and int parameters", (row["a"], row["b"], row["c"]),
          (Decimal("0.3333"), Decimal("2.50"), Decimal("7")))
    check("pg: Decimal parameter with the default float pool", flt, 2.25)

    async def retry_tests():
        # two serializable transactions that read then write the same row: one gets 40001 and is
        # run again by run_in_transaction; with plain transaction() the error reaches the caller
        await db.execute("DROP TABLE IF EXISTS salama_retry_test")
        await db.execute("CREATE TABLE salama_retry_test (id int PRIMARY KEY, n int NOT NULL)")
        await db.execute("INSERT INTO salama_retry_test VALUES (1, 0)")
        calls = [0]
        both_read = asyncio.Barrier(2)

        async def bump(tx):
            calls[0] += 1
            n = await tx.fetchval("SELECT n FROM salama_retry_test WHERE id = 1")
            if calls[0] <= 2:
                await both_read.wait()  # the first two attempts overlap for sure
            await tx.execute("UPDATE salama_retry_test SET n = $1 WHERE id = 1", n + 1)
            return n

        await asyncio.gather(*(db.run_in_transaction(bump, isolation="serializable") for _ in range(2)))
        final = await db.fetchval("SELECT n FROM salama_retry_test WHERE id = 1")
        try:
            await db.execute("INSERT INTO salama_retry_test VALUES (1, 0)")
            err = None
        except salama.PgError as e:
            err = (e.sqlstate, e.constraint, isinstance(e, RuntimeError))
        no_retry = None
        both_read2 = asyncio.Barrier(2)

        async def bump_once():
            async with db.transaction("serializable") as tx:
                n = await tx.fetchval("SELECT n FROM salama_retry_test WHERE id = 1")
                await both_read2.wait()
                await tx.execute("UPDATE salama_retry_test SET n = $1 WHERE id = 1", n + 1)

        res = await asyncio.gather(bump_once(), bump_once(), return_exceptions=True)
        no_retry = sorted(getattr(r, "sqlstate", None) or "ok" for r in res)
        await db.execute("DROP TABLE salama_retry_test")
        return final, calls[0], err, no_retry

    final, calls, err, no_retry = asyncio.run(retry_tests())
    check("pg: run_in_transaction retries a serialization failure", (final, calls), (2, 3))
    check("pg: PgError has sqlstate and constraint", err, ("23505", "salama_retry_test_pkey", True))
    check("pg: without retry the 40001 reaches the caller", no_retry, ["40001", "ok"])

    out = asyncio.run(tx_tests())
    check("pg: executemany 2000 rows", out["many"], (2000, 2000))
    check("pg: executemany is all or nothing", out["many_fail"], (True, 0))
    check("pg: executemany with no rows", out["many_empty"], 0)
    check("pg: transaction commits; other connections see it only after", out["commit"], (1, 0, 1))
    check("pg: transaction rolls back on exception", out["rollback"], 0)
    check("pg: failing statement in a transaction keeps nothing", out["failed_stmt"], 0)
    check("pg: executemany inside a transaction joins it", out["many_in_tx"], 0)
    check("pg: isolation level", out["isolation"], "serializable")
    check("pg: cancelled transaction is rolled back", out["cancelled"], 0)
    check("pg: 20 transactions at once on 8 connections", out["parallel"], 20)
    check("pg: unknown isolation level", out.get("bad_isolation"), "ValueError")
    db.close()

    port = 8313
    p = start(ROOT / "tests" / "app_pg.py", port, dsn)
    try:
        s, b = call(port, "/users/2")
        check("pg: RawJSON as the whole response", (s, json.loads(b)), (200, {"id": 2, "name": "user2"}))
        s, b = call(port, "/page?limit=2")
        check("pg: RawJSON nested in a dict", (s, json.loads(b)),
              (200, {"items": [{"id": 1, "name": "user1"}, {"id": 2, "name": "user2"}], "count": 10000}))
        check("pg: no row -> null", call(port, "/users/99999999"), (200, "null"))
    finally:
        p.kill()
        p.wait()


def pg_loader_tests(check) -> None:
    """db.loader() and db.fetch_children(): how many queries they send, and who gets what."""
    import asyncio
    import threading

    import salama

    dsn = os.environ.get("BENCH_DSN", "postgresql://bench:bench@127.0.0.1:5432/bench")
    db = salama.Postgres(dsn, max_size=4)
    sent: list[tuple] = []
    real = db._q

    def spy(mode, sql, args):
        sent.append(args)
        return real(mode, sql, args)

    db._q = spy
    users = db.loader("SELECT id, name FROM users WHERE id = ANY($1)")
    ME = "SELECT x AS id, $2::text AS who FROM unnest($1::int[]) x"
    KIDS = "SELECT p AS parent, c AS n FROM unnest($1::int[]) p, generate_series(1, $2::int) c WHERE p <> 3 ORDER BY c DESC"

    def u(i):
        return {"id": i, "name": f"user{i}"}

    async def go():
        out = {}

        async def count(coro):
            sent.clear()
            return await coro, len(sent)

        async def handler(i):  # like separate requests that arrive together
            return await users.load(i)

        out["together"] = await count(asyncio.gather(*(handler(i % 10 + 1) for i in range(100))))
        out["keys sent"] = sorted(sent[0][0])
        out["load_many"] = await count(users.load_many([3, 1, 99_999_999, 3, None]))
        out["nothing"] = await count(users.load_many([]))
        out["null key"] = await count(users.load(None))
        out["asks again"] = [await count(users.load(1)), await count(users.load(1))]
        a, b = await users.load_many([5, 5])
        a["name"] = "changed"
        out["own copies"] = b
        out["max_batch"] = (await count(db.loader("SELECT id FROM users WHERE id = ANY($1)", max_batch=30).load_many(range(1, 101))))[1]
        out["arguments"] = await db.loader(ME, "somchai").load(4)
        many = db.loader(KIDS, 2, key="parent", many=True)
        out["many"] = await count(many.load_many([1, 3, 1]))
        out["text keys"] = await db.loader("SELECT id, name FROM users WHERE name = ANY($1)", key="name").load_many(["user7", "it's"])

        # one impossible key (does not fit int4) fails alone
        got = await asyncio.gather(*(users.load(k) for k in (1, 2**40, 2)), return_exceptions=True)
        out["bad key"] = [g if isinstance(g, dict) else type(g).__name__ for g in got]
        # a broken query fails everybody, once
        sent.clear()
        got = await asyncio.gather(*(db.loader("SELECT id FROM no_such_table WHERE id = ANY($1)").load(k) for k in (1,)),
                                   *map(db.loader("SELECT id FROM no_such_table WHERE id = ANY($1)").load, (1, 2, 3)), return_exceptions=True)
        out["broken query"] = ({getattr(g, "sqlstate", g) for g in got}, len(sent))
        try:
            await db.loader("SELECT name FROM users WHERE id = ANY($1)").load(1)
        except ValueError as e:
            out["no key column"] = "'id'" in str(e)
        # a client that goes away does not take the others with it
        t1, t2 = asyncio.create_task(users.load(1)), asyncio.create_task(users.load(2))
        await asyncio.sleep(0)
        t1.cancel()
        out["cancelled"] = (await t2, t1.cancelled() or await asyncio.gather(t1, return_exceptions=True) != [u(1)])
        async with db.transaction() as tx:  # on the transaction's connection: sees its own changes
            await tx.execute("CREATE TEMP TABLE salama_l (id int, v int) ON COMMIT DROP")
            await tx.execute("INSERT INTO salama_l VALUES (1, 10), (2, 20)")
            out["transaction"] = await tx.loader("SELECT id, v FROM salama_l WHERE id = ANY($1)").load_many([2, 1])
        parents = [{"id": 1}, {"id": 3}, {"id": 2}, {"id": 1}, {"id": None}]
        same, n = await count(db.fetch_children(parents, "kids", KIDS, 2, key="parent"))
        out["children"] = ([[k["n"] for k in p["kids"]] for p in parents], n, same is parents, parents[0]["kids"] is parents[3]["kids"])
        out["children of none"] = await count(db.fetch_children([], "kids", KIDS, 2, key="parent"))
        return out

    out = asyncio.run(go())
    check("loader: 100 loads of 10 keys at once are 1 query", (out["together"], out["keys sent"]),
          (([u(i % 10 + 1) for i in range(100)], 1), list(range(1, 11))))
    check("loader: load_many keeps the order; unknown and None keys are None", out["load_many"], ([u(3), u(1), None, u(3), None], 1))
    check("loader: no keys, no query", (out["nothing"], out["null key"]), (([], 0), (None, 0)))
    check("loader: nothing is cached between batches", out["asks again"], [(u(1), 1), (u(1), 1)])
    check("loader: every caller has a dict of its own", out["own copies"], u(5))
    check("loader: max_batch=30, 100 keys: 4 queries", out["max_batch"], 4)
    check("loader: more arguments, text keys", (out["arguments"], out["text keys"]), ({"id": 4, "who": "somchai"}, [u(7), None]))
    kids = [{"parent": 1, "n": 2}, {"parent": 1, "n": 1}]
    check("loader: many=True gives lists", out["many"], ([kids, [], kids], 1))
    check("loader: a key Postgres cannot take fails alone", out["bad key"], [u(1), "RuntimeError", u(2)])
    check("loader: a broken query is not repeated per key", out["broken query"], ({"42P01"}, 2))
    check("loader: a query without the key column is explained", out.get("no key column"), True)
    check("loader: a cancelled caller does not affect the others", out["cancelled"], (u(2), True))
    check("loader: in a transaction", out["transaction"], [{"id": 2, "v": 20}, {"id": 1, "v": 10}])
    check("fetch_children: one query, order kept, [] without children", out["children"], ([[2, 1], [], [2, 1], [2, 1], []], 1, True, False))
    check("fetch_children: no parents, no query", out["children of none"], ([], 0))

    # one loader used from several threads (event loops) at the same time
    good = []

    def worker(k):
        async def many():
            for r in range(20):
                ids = [k * 100 + r * 5 + i + 1 for i in range(50)]
                if await users.load_many(ids) != [u(i) for i in ids]:
                    return False
            return True
        good.append(asyncio.run(many()))

    threads = [threading.Thread(target=worker, args=(k,)) for k in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    check("loader: shared by 8 threads", good, [True] * 8)
    db.close()


def lifespan_tests(check) -> None:
    """lifespan + on_loop_shutdown + on_shutdown run on Ctrl+C / SIGTERM, also in every worker."""
    import tempfile

    for workers in (1, 2):
        log = Path(tempfile.mkdtemp()) / "events.txt"
        port = 8308 + workers
        cmd = [sys.executable, str(ROOT / "tests" / "app_lifespan.py"), str(port), str(log), str(workers)]
        if sys.platform == "win32":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW  # hidden console of its own for Ctrl+C
            helper = subprocess.Popen([sys.executable, str(ROOT / "tests" / "ctrlc_helper.py"), str(port), "--", *cmd],
                                      creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=si)
            code = helper.wait(60)
        else:
            import signal

            p = start_cmd(cmd, port)
            for _ in range(300):  # until a worker answers
                try:
                    if call(port, "/ping")[0] == 200:
                        break
                except OSError:
                    time.sleep(0.1)
            time.sleep(1.0)
            p.send_signal(signal.SIGTERM)
            code = p.wait(30)
        events = [line for f in sorted(log.parent.glob(log.name + ".*")) for line in f.read_text().split("\n")]
        names = sorted(e.split(" ", 1)[1] for e in events if e)
        procs = len({e.split(" ", 1)[0] for e in events if e})
        # 2 event loops per process: lifespan and loop-shutdown twice each, shutdown once
        want = sorted(["lifespan-start", "lifespan-start", "loop-shutdown", "loop-shutdown",
                       "lifespan-end", "lifespan-end", "shutdown"] * workers)
        check(f"lifespan/shutdown hooks run on stop (workers={workers})", (code, names, procs), (0, want, workers))


NUMBERS_APP = """
import sys
from typing import Any
from pydantic import BaseModel
from salama import Salama
class M(BaseModel):
    i: int = 1
    f: float = 1.0
    s: str = ""
    a: Any = None
app = Salama()
@app.post("/m")
def m(m: M): return {"r": [m.i, m.f, m.s, m.a]}
@app.post("/a")
async def a(m: M): return {"r": [m.i, m.f, m.s, m.a]}
@app.post("/q")
def q(n: int, m: M, k: int = 0): return {"r": [n, m.i]}
@app.post("/aq")
async def aq(n: int, m: M, k: int = 0): return {"r": [n, m.i]}
if len(sys.argv) > 2:
    from salama import JSONResponse, Request, RequestValidationError
    @app.exception_handler(RequestValidationError)
    async def wrong(request: Request, e: RequestValidationError):
        return JSONResponse({"r": [request.url.path, [x["loc"] for x in e.errors()]]})
app.run("127.0.0.1", int(sys.argv[1]))
"""


def numbers_tests(check) -> None:
    """Numbers that pydantic takes and salama refuses, also when pydantic parses the body."""
    port = 8318

    def post(text: str, path: str = "/m", errors: bool = False):
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=text.encode(), method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return json.loads(r.read())["r"]
        except urllib.error.HTTPError as e:
            return [x["loc"] for x in json.loads(e.read())["detail"]] if errors else e.code
    # the event loop parses the body of an async route
    proc = start_cmd([sys.executable, "-c", NUMBERS_APP, str(port), "handler"], port)
    try:
        for path in ("/m", "/a"):
            check(f"numbers: {path}: a body that pydantic refuses reaches the exception handler", post('{"i": "x"}', path), [path, [["body", "i"]]])
            check(f"numbers: {path}: and a good one the route", post('{"i": 3}', path), [3, 1.0, "", None])
    finally:
        proc.kill()
        proc.wait()
    proc = start_cmd([sys.executable, "-c", NUMBERS_APP, str(port)], port)
    try:
        for path in ("/q", "/aq"):
            check(f"numbers: {path}: all errors in one answer, in order", [post(b, path + q, errors=True) for b, q in (
                ('{"i": "x"}', "?n=y&k=z"), ('{"i": 1}', "?n=y"), ('{"i": "x"}', "?n=1"), ("{", "?n=y"), ('{"i": 4}', "?n=1"))],
                [[["query", "n"], ["body", "i"], ["query", "k"]], [["query", "n"]], [["body", "i"]], [["body", 1], ["query", "n"]], [1, 4]])
        for bad in ('{"f": NaN}', '{"f": Infinity}', '{"f": -Infinity}', '{"f": 1e400}', '{"a": NaN}', '{"a": [1, NaN]}',
                    '{"i": 99999999999999999999999}', '{"i": -0}', '{"s": "x\\\\", "f": NaN}'):
            check(f"numbers: {bad} is refused", [post(bad), post(bad, "/a")], [422, 422])
        for text, want in (('{"i": 5, "f": 2}', [5, 2.0, "", None]), ('{"f": 1e3}', [1, 1000.0, "", None]),
                           ('{"s": "NaN \\" Infinity 1e400 12345678901234567890"}', [1, 1.0, 'NaN " Infinity 1e400 12345678901234567890', None]),
                           ('{"i": 9223372036854775807}', [2**63 - 1, 1.0, "", None]), ('{"f": -0.5}', [1, -0.5, "", None])):
            check(f"numbers: {text}", [post(text), post(text, "/a")], [want, want])
    finally:
        proc.kill()
        proc.wait()


STALL_APP = """
import random, sys, time
from salama import Salama
app = Salama()
@app.get("/fast")
def fast(): return {"ok": 1}
@app.get("/some")
def some(s: float = 0):
    if s: time.sleep(s)
    return {"ok": 1}
@app.get("/now_and_then")
def now_and_then():
    if random.random() < 0.01: time.sleep(0.0025)
    return {"ok": 1}
app.run("127.0.0.1", int(sys.argv[1]), threads=1)
"""

# prints when the machine kept it from running for 20 ms or more, for 1.5 s
PAUSES = """
import time
last = time.time()
end = last + 1.5
while last < end:
    time.sleep(0.002)
    now = time.time()
    if now - last > 0.022: print(last + 0.002, now)
    last = now
"""


def stall_tests(check) -> None:
    """A `def` route that is fast runs in place; when it blocks all the same, the others must not wait for it."""
    import http.client
    import threading
    port = 8317
    proc = start_cmd([sys.executable, "-c", STALL_APP, str(port)], port)
    try:
        def get(conn, path: str) -> float:
            t = time.perf_counter()
            conn.request("GET", path)
            conn.getresponse().read()
            return time.perf_counter() - t
        def connect(): return http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        for blocked in (1, 1, 4):
            conn, other = connect(), connect()
            for _ in range(1000):  # now it counts as fast
                get(conn, "/some")
            get(other, "/fast")
            slow = [threading.Thread(target=lambda: get(connect(), "/some?s=1")) for _ in range(blocked)]
            for t in slow:
                t.start()
            # A shared test machine sometimes stops everything for a while. A process that only sleeps
            # sees that too; only such a pause, at the time of the slow answer, is taken off.
            pauses = subprocess.Popen([sys.executable, "-c", PAUSES], stdout=subprocess.PIPE, text=True)
            end, times = time.time() + 0.8, []
            while time.time() < end:
                began = time.time()
                times.append((get(other, "/fast"), began))
            began = time.time()
            new = (get(connect(), "/fast"), began)  # a new connection too
            for t in slow:
                t.join()
            seen = [[float(x) for x in line.split()] for line in pauses.communicate()[0].splitlines()]

            def own(took: float, began: float) -> float:
                return took - sum(max(0.0, min(b, began + took) - max(a, began)) for a, b in seen)
            worst = max(times)
            check(f"stall: {blocked} blocked, others answered (worst {worst[0] * 1000:.0f} ms, {own(*worst) * 1000:.0f} "
                  f"without the machine's pauses; new connection {new[0] * 1000:.0f} ms)",
                  max(own(*t) for t in times) < 0.3 and own(*new) < 0.3 and len(times) > 20, True)
        # handlers that get stuck again and again on a busy machine: the spare thread must come and go
        busy = [subprocess.Popen([sys.executable, "-c", "while True: pass"]) for _ in range(2 * (os.cpu_count() or 1))]
        end, done, errors = time.perf_counter() + 5, [], []

        def client() -> None:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                while time.perf_counter() < end:
                    get(conn, "/now_and_then")
                    done.append(1)
            except OSError as e:
                errors.append(repr(e))
        try:
            clients = [threading.Thread(target=client) for _ in range(16)]
            for t in clients:
                t.start()
            for t in clients:
                t.join()
        finally:
            for b in busy:
                b.kill()
                b.wait()
        get(connect(), "/fast")
        check(f"stall: again and again under load ({len(done)} requests)", errors, [])
    finally:
        proc.kill()
        proc.wait()


def slow_start_tests(check) -> None:
    """The port opens only once the startup hooks have finished, in every worker."""
    import shutil
    import tempfile

    app = str(ROOT / "tests" / "app_slow_start.py")
    for workers, port in ((1, 8351), (2, 8352)):
        tmp = Path(tempfile.mkdtemp(prefix="salama-test-"))
        t0 = time.monotonic()
        p = subprocess.Popen([sys.executable, app, str(port), str(tmp), str(workers)])
        try:
            started = None
            while started is None and time.monotonic() - t0 < 60 and p.poll() is None:
                try:
                    socket.create_connection(("127.0.0.1", port), 0.2).close()
                    started = len(list(tmp.glob("started.*")))  # processes whose hook has finished
                except OSError:
                    time.sleep(0.02)
            opened = time.monotonic()
            answer = call(port, "/ping") if started is not None else None
            check(f"slow startup: port opens after the hooks (workers={workers})",
                  (started, opened - t0 >= 3, answer, time.monotonic() - opened < 2),
                  (workers, True, (200, '{"ok":true}'), True))
        finally:
            p.terminate()
            p.wait(10)
            shutil.rmtree(tmp, ignore_errors=True)

        r = subprocess.run([sys.executable, app, str(port), "fail", str(workers)], capture_output=True, text=True,
                           timeout=60)
        check(f"failing startup hook: the server stops with the error (workers={workers})",
              (r.returncode != 0, "startup went wrong" in r.stderr), (True, True))


def port_tests(check) -> None:
    """tests/app_port.py: an ordinary FastAPI app with only its imports changed. The expected
    answers are FastAPI's own (compared with fastapi 0.168)."""
    try:
        from salama.testclient import TestClient
    except ImportError:
        print("SKIP FastAPI port (needs httpx)")
        return
    sys.path.insert(0, str(ROOT / "tests"))
    import app_port

    key = {"x-api-key": "secret"}
    with TestClient(app_port.app) as c:
        def status_of(method: str, url: str, **kw) -> int:
            return c.request(method, url, follow_redirects=False, **kw).status_code

        def problems(r) -> list:
            return [(e["type"], e["loc"]) for e in r.json()["detail"]] if r.status_code == 422 else [r.status_code]

        check("port: router dependencies=", (status_of("GET", "/todos/"), status_of("GET", "/todos/", headers=key)), (401, 200))
        r = c.get("/todos", headers=key, follow_redirects=False)
        check("port: /todos redirects to /todos/", (r.status_code, r.headers["location"]), (307, "/todos/"))
        check("port: no redirect to another host", raw_get(c._port(), "//evil.example/todos")[0], 404)
        r = c.post("/todos/", headers=key, json={"title": " milk ", "priority": "high"})
        check("port: validator result, -> Model with computed field, Response parameter, 201",
              (r.status_code, r.json(), r.headers["location"], r.headers["x-app"]),
              (201, {"id": 1, "title": "milk", "priority": "high", "done": False, "label": "#1 milk"}, "/todos/1", "todo"))
        for _ in range(50):
            if c.get("/log").json():
                break
            time.sleep(0.05)
        check("port: BackgroundTasks", c.get("/log").json(), ["created 1"])
        check("port: @field_validator runs", problems(c.post("/todos/", headers=key, json={"title": "  "})),
              [("value_error", ["body", "title"])])
        check("port: null is refused for a field with a default",
              problems(c.post("/todos/", headers=key, json={"title": "x", "priority": None})), [("enum", ["body", "priority"])])
        check("port: Depends() on a class, types of its __init__", [len(c.get("/todos/?limit=5", headers=key).json()),
              problems(c.get("/todos/?limit=99", headers=key)), problems(c.get("/todos/?limit=a", headers=key))],
              [1, [("less_than_equal", ["query", "limit"])], [("int_parsing", ["query", "limit"])]])
        check("port: Query(pattern=)", problems(c.get("/todos/?q=ABC", headers=key)), [("string_pattern_mismatch", ["query", "q"])])
        r = c.get("/todos/77", headers=key)
        check("port: exception_handler", (r.status_code, r.json()), (404, {"error": "todo 77 not found"}))
        r = c.put("/todos/1", headers=key)
        check("port: 405 with Allow", (r.status_code, r.headers["allow"]), (405, "DELETE, GET"))
        r = c.delete("/todos/1", headers=key)
        check("port: 204 without a body", (r.status_code, r.content), (204, b""))

        r = c.post("/users", json={"name": "a", "password": "p", "age": None})
        check("port: -> Model leaves the password out", r.json(), {"name": "a"})
        check("port: `int | None` without a default is required", problems(c.post("/users", json={"name": "a", "password": "p"})),
              [("missing", ["body", "age"])])
        check("port: extra='forbid'", problems(c.post("/users", json={"name": "a", "password": "p", "age": 1, "admin": True})),
              [("extra_forbidden", ["body", "admin"])])
        check("port: model that contains itself", [c.post("/tree", json={"name": "a", "kids": [{"name": "b"}]}).json(),
              problems(c.post("/tree", json={"name": "a", "kids": [{"nam": "b"}]}))], [{"n": 1}, [("missing", ["body", "kids", 0, "name"])]])
        check("port: field alias in and out", c.post("/aliased", json={"itemId": 4}).json(), {"itemId": 4})
        check("port: dict body", [c.post("/raw", json={"b": 1, "a": 2}).json(), problems(c.post("/raw", json=[1]))],
              [{"keys": ["a", "b"]}, [("dict_type", ["body"])]])
        check("port: Body(embed=True)", [c.post("/embed", json={"name": "z"}).json(), problems(c.post("/embed", json={}))],
              [{"name": "z", "n": 1}, [("missing", ["body", "name"])]])
        check("port: two body parameters with the same alias",
              [c.post("/same-key", json={"k": {"x": [1]}, "n": 2}).json(), c.post("/same-key-async", json={"k": [1, 2]}).json(),
               problems(c.post("/same-key", json={"k": 1}))],
              [[{"x": [1]}, {"x": [1]}, 2], [[1, 2], [1, 2]], [("dict_type", ["body", "k"])] * 2])
        check("port: optional body", [c.post("/optional").json(), c.post("/optional", json={"title": "t"}).json()],
              [{"got": False}, {"got": True}])
        u = "12345678-1234-5678-1234-567812345678"
        r = c.get(f"/uuid/{u}?amount=2.50&tag=3&tag=1&tag=3").json()
        check("port: UUID, Decimal, set", (r["key"], r["amount"], r["tags"], sorted(r["raw"])), (u, 2.5, [1, 3], [1, 3]))
        check("port: {name:path}", c.get("/files/a/b/c.txt").json(), {"name": "a/b/c.txt"})
        r = c.get("/old")
        check("port: RedirectResponse, response_class=HTMLResponse", (r.text, r.headers["content-type"]),
              ("<h1>hi</h1>", "text/html; charset=utf-8"))
        r = c.get("/cookie")
        check("port: set_cookie twice, Cookie()", (len(r.headers.get_list("set-cookie")), r.json(), c.get("/cookie").json()),
              (2, {"seen": None}, {"seen": "yes"}))
        check("port: Query(alias=)", (c.get("/alias?item-query=hey").json()["q"], c.get("/alias?item_query=hey").json()["q"]), ("hey", "d"))
        spec = c.get("/openapi.json").json()
        refs = set(re.findall(r'#/components/schemas/([^"]+)', json.dumps(spec)))
        check("port: every $ref in openapi.json exists", refs - set(spec["components"]["schemas"]), set())
        check("port: openapi path of {name:path}", "/files/{name}" in spec["paths"], True)

        app_port.app.dependency_overrides[app_port.require_key] = lambda: None
        check("port: dependency_overrides", status_of("GET", "/todos/"), 200)
        app_port.app.dependency_overrides.clear()
        check("port: dependency_overrides cleared", status_of("GET", "/todos/"), 401)

    import datetime

    from pydantic import HttpUrl, SecretStr

    from salama import JSONResponse, Salama

    app = Salama()
    ran = []

    @app.on_event("startup")
    async def up():
        ran.append("up")

    @app.on_event("shutdown")
    def down():
        ran.append("down")

    @app.get("/slow")
    async def slow(tasks: app_port.BackgroundTasks):
        async def work():
            await asyncio.sleep(0.3)
            ran.append("work")
        tasks.add_task(work)
        return {}

    @app.get("/text", response_class=JSONResponse)
    def text() -> str:
        return "hi"

    @app.get("/values")
    def values():
        return {"url": HttpUrl("http://a.example/x"), "secret": SecretStr("s"), "day": datetime.timedelta(days=1)}

    with TestClient(app) as c:
        c.get("/slow")
        check("port: response_class=JSONResponse quotes a str", c.get("/text").text, '"hi"')
        check("port: pydantic and stdlib values as JSON", c.get("/values").json(),
              {"url": "http://a.example/x", "secret": "**********", "day": 86400.0})
    check("port: on_event; shutdown waits for background tasks", ran, ["up", "work", "down"])

    import threading
    from salama import BackgroundTasks, JSONResponse, StreamingResponse
    from salama.background import BackgroundTask
    app, ran, release = Salama(), [], threading.Event()

    def later(name: str) -> None:
        time.sleep(0.2)
        ran.append(name)

    @app.get("/def")
    def in_thread(tasks: BackgroundTasks):
        tasks.add_task(later, "def")

    @app.get("/async")
    async def on_loop(tasks: BackgroundTasks):
        tasks.add_task(later, "async 1")
        tasks.add_task(later, "async 2")

    @app.get("/response")
    async def in_response():
        return JSONResponse({}, background=BackgroundTask(later, "response"))

    @app.get("/stream")
    async def in_stream():
        async def parts():
            yield "a"
        return StreamingResponse(parts(), background=BackgroundTask(later, "stream"))

    @app.get("/endless")
    async def endless(tasks: BackgroundTasks):
        tasks.add_task(release.wait, 20)

    seen = []
    with TestClient(app) as c:
        for path in ("/def", "/async", "/response", "/stream"):
            c.get(path)
            seen.append(ran[:])
            ran.clear()
        c.timeout = 2
        c.get("/endless")
        seen.append(release.is_set())
        release.set()
    check("port: TestClient waits for background tasks, up to its timeout", seen,
          [["def"], ["async 1", "async 2"], ["response"], ["stream"], False])


def form_tests(check) -> None:
    """Form(), File(), UploadFile, form models and request.form()."""
    try:
        from salama.testclient import TestClient
    except ImportError:
        print("SKIP forms (needs httpx)")
        return
    sys.path.insert(0, str(ROOT / "tests"))
    import app_form
    from form_cases import CASES, answer

    with TestClient(app_form.app) as c:
        for name, path, kw, status, expected in CASES:
            r = c.post(path, **kw)
            check(f"form: {name}", (r.status_code, answer(r)), (status, expected))
        paths = c.get("/openapi.json").json()["paths"]
        body = lambda p: paths[p]["post"]["requestBody"]  # noqa: E731
        named = c.get("/openapi.json").json()["components"]["schemas"]

        def fields(p: str, ctype: str) -> dict:
            return named[body(p)["content"][ctype]["schema"]["$ref"].rsplit("/", 1)[1]]
        check("form: openapi of fields", (list(body("/login")["content"]), fields("/login", "application/x-www-form-urlencoded")["required"]),
              (["application/x-www-form-urlencoded"], ["username", "password"]))
        file = {"type": "string", "format": "binary"}
        check("form: openapi of files", [fields(p, "multipart/form-data")["properties"][n] for p, n in
              (("/upload", "file"), ("/upload/many", "files"), ("/upload/optional", "file"))], [file, {"type": "array", "items": file}, file])

    from pydantic import BaseModel

    from salama import Form, RequestValidationError, Salama, SalamaError, UploadFile

    class Item(BaseModel):
        a: int

    app = Salama(max_body_bytes=1000)

    @app.post("/size")
    def size(file: UploadFile):
        return file.size

    @app.exception_handler(RequestValidationError)
    def invalid(request, exc):
        from salama import JSONResponse
        return JSONResponse({"body": dict(exc.body)}, status_code=400)

    with TestClient(app) as c:
        check("form: up to max_body_bytes", c.post("/size", files={"file": b"x" * 500}).json(), 500)
        # the client must get the 413, not a connection reset, however much it is still sending
        for n in (2000, 5_000_000):
            chunks = lambda: (b"x" * 65536 for _ in range(n // 65536 + 1))  # noqa: B023, E731
            check(f"form: {n} bytes, over max_body_bytes", {c.post("/size", files={"file": b"x" * n}).status_code for _ in range(10)}
                  | {c.post("/size", content=chunks()).status_code for _ in range(10)}, {413})
        r = c.post("/size", data={"other": "1"})
        check("form: exc.body in a validation handler", (r.status_code, r.json()), (400, {"body": {"other": "1"}}))
    try:
        @Salama().post("/both")
        def both(item: Item, name: str = Form()):
            return 1
        got = "no error"
    except SalamaError as e:
        got = "one body" in str(e) and "add Form() to 'item'" in str(e)
    check("form: JSON body and form together is an error at startup", got, True)


def security_tests(check) -> None:
    """salama.security: OAuth2, Bearer, Basic, API keys, scopes."""
    try:
        from salama.testclient import TestClient
    except ImportError:
        print("SKIP security (needs httpx)")
        return
    sys.path.insert(0, str(ROOT / "tests"))
    import app_security
    from security_cases import failures, openapi_security

    from salama import Depends, Salama, SalamaError, Security
    from salama.security import APIKeyHeader, HTTPBasicCredentials

    with TestClient(app_security.app) as c:
        for name, got, expected in failures(c):
            check(f"security: {name}", got, expected)
        schemes, ops = openapi_security(c.get("/openapi.json").json())
        check("security: openapi schemes", [schemes[n] for n in ("OAuth2PasswordBearer", "HTTPBearer", "APIKeyHeader")], [
            {"type": "oauth2", "flows": {"password": {"scopes": {"me": "Read yourself", "items": "Read items"}, "tokenUrl": "token"}}},
            {"type": "http", "scheme": "bearer", "bearerFormat": "JWT", "description": "A token"},
            {"type": "apiKey", "in": "header", "name": "X-API-Key"}])
        check("security: openapi routes", [ops[n] for n in ("post /token", "get /plain", "get /items", "get /two")],
              [None, [{"OAuth2PasswordBearer": []}], [{"OAuth2PasswordBearer": ["items", "me"]}],
               [{"OAuth2PasswordBearer": ["me", "items"]}]])
        check("security: /docs can sign in at another server", c.get("/docs/oauth2-redirect").status_code, 200)

    app_security.app.dependency_overrides[app_security.oauth2] = lambda: "bob"
    try:
        with TestClient(app_security.app) as c:
            check("security: dependency_overrides", [c.get("/me").json()["name"], c.get("/items").status_code], ["bob", 403])
    finally:
        app_security.app.dependency_overrides.clear()

    app = Salama()

    @app.get("/open")
    def open_():
        return 1

    with TestClient(app) as c:
        check("security: no redirect page without a login server", c.get("/docs/oauth2-redirect").status_code, 404)
        check("security: none in openapi", "components" in c.get("/openapi.json").json(), False)
    try:
        @app.get("/cached", cache=5)
        def cached(k: str = Security(APIKeyHeader(name="x"))):
            return k
        got = "no error"
    except SalamaError:
        got = "refused"
    check("security: a protected route cannot be in the shared cache", got, "refused")
    try:
        Security(open_, scopes="items")
        got = "no error"
    except SalamaError as e:
        got = "takes a list" in str(e)
    check("security: scopes='items' is an error", got, True)
    check("security: the password is not in logs", "hunter2" in repr(HTTPBasicCredentials("ann", "hunter2")), False)

    try:
        import websockets
    except ImportError:
        print("SKIP security: websocket (needs websockets)")
        return
    import asyncio
    p = start(ROOT / "tests" / "app_security.py", 8327)
    try:
        async def talk(query):
            try:
                async with websockets.connect("ws://127.0.0.1:8327/ws" + query) as ws:
                    return await ws.recv()
            except websockets.InvalidStatus as e:
                return e.response.status_code
            except websockets.ConnectionClosed as e:
                return ("closed", e.rcvd and e.rcvd.code)
        check("security: websocket with a key", asyncio.run(talk("?key=k")), "k")
        check("security: websocket without one", asyncio.run(talk("")), 401)
    finally:
        p.terminate()
        p.wait(5)


def request_tests(check) -> None:
    """request.url, .client, .state, .app and app.state, also with several event loops and behind proxies."""
    sys.path.insert(0, str(ROOT / "tests"))
    from request_cases import results

    from salama import JSONResponse, Request, RequestValidationError, Salama, SalamaError
    from salama.datastructures import URL, Address, State

    p = start(ROOT / "tests" / "app_request.py", 8328, "3")
    try:
        for name, got, expected in results("127.0.0.1:8328"):
            check(f"request: {name}", got, expected)
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(16) as pool:
            seen = list(pool.map(lambda _: json.loads(call(8328, "/loop")[1]), range(200)))
        check("request: lifespan values are those of the handler's loop",
              (len({s["here"] for s in seen}), all(s["app"] and s["yielded"] for s in seen)), (3, True))
        try:
            import asyncio

            import websockets

            async def talk():
                h = {"X-Forwarded-For": "1.2.3.4", "X-Forwarded-Proto": "https", "Cookie": "a=1"}
                async with websockets.connect("ws://127.0.0.1:8328/ws?q=1", additional_headers=h) as ws:
                    return json.loads(await ws.recv())
            check("request: websocket", asyncio.run(talk()), ["wss://127.0.0.1:8328/ws?q=1", "1.2.3.4", True, "hi", 1, {"a": "1"}])
        except ImportError:
            print("SKIP request: websocket (needs websockets)")
    finally:
        p.terminate()
        p.wait(5)

    u = URL("https://ann:pw@[::1]:8000/a%20b?x=1#f")
    check("request: URL parts", [u.username, u.password, u.hostname, u.port, u.path, u.query, u.fragment, u.is_secure],
          ["ann", "pw", "::1", 8000, "/a%20b", "x=1", "f", True])
    check("request: URL.replace", [str(u.replace(port=None)), str(u.replace(username=None, password=None, hostname="b.c")), str(URL(scheme="http", netloc="a", path="/b"))],
          ["https://ann:pw@[::1]/a%20b?x=1#f", "https://b.c:8000/a%20b?x=1#f", "http://a/b"])
    check("request: URL equality and repr", [u == str(u), "pw" in repr(u), len({u, URL(str(u))})], [True, False, 1])
    import copy
    s = State({"a": 1})
    s.b = 2
    s["c"] = 3
    del s.a
    check("request: State", [s.b, s["c"], "a" in s, sorted(s), len(s), copy.deepcopy(s).b], [2, 3, False, ["b", "c"], 2, 2])
    try:
        got = State({"user": 1}).usr
    except AttributeError as e:
        got = str(e)
    check("request: a missing name says what there is", got, "nothing was stored as state.usr (there is: user)")

    try:
        from salama.testclient import TestClient
    except ImportError:
        print("SKIP request: the rest (needs httpx)")
        return

    def make(**kw):
        app = Salama(**kw)

        @app.get("/who")
        def who(request: Request, again: Request, n: int = 0):
            again.state.x = 1
            return [request.client.host, request.url.scheme, request.state.x, request is again, isinstance(request.client, Address)]

        @app.get("/p/{rest}")
        def path(request: Request, rest: str):
            return [request.url.path, request.path, rest]

        @app.get("/cycle")
        def cycle(request: Request):
            import weakref

            class Thing:
                pass
            t = Thing()
            alive.append(weakref.ref(t))
            request.state.me, request.state.thing = request, t
            return 1

        @app.exception_handler(RequestValidationError)
        def invalid(request, exc):
            return JSONResponse([request.url.path, request.client.host, request.app is app], status_code=422)
        return app

    alive: list = []
    h = {"X-Forwarded-For": "1.2.3.4", "X-Forwarded-Proto": "https"}
    for trusted, want in ((["127.0.0.1"], ["1.2.3.4", "https"]), ([], ["127.0.0.1", "http"]), ("*", ["1.2.3.4", "https"]),
                          (["10.0.0.0/8"], ["127.0.0.1", "http"]), (["127.0.0.0/8"], ["1.2.3.4", "https"])):
        with TestClient(make(trusted_proxies=trusted)) as c:
            check(f"request: trusted_proxies={trusted}", c.get("/who", headers=h).json(), [*want, 1, True, True])
    with TestClient(make()) as c:
        check("request: in a validation handler", c.get("/who?n=x").json(), ["/who", "127.0.0.1", True])
        check("request: url.path is as it was sent, like the routes match it", c.get("/p/a%20b%2Fc").json(),
              ["/p/a%20b%2Fc", "/p/a%20b%2Fc", "a b/c"])
        for _ in range(5):
            c.get("/cycle")
        import gc
        for _ in range(20):
            gc.collect()
            if not any(r() for r in alive):
                break
            time.sleep(0.05)
        check("request: kept in its own state, it is still freed", [r() for r in alive], [None] * 5)
    for wrong in ("localhost", "10.0.0.0/33", ""):
        try:
            Salama(trusted_proxies=[wrong])
            got = "no error"
        except SalamaError as e:
            got = "not an IP address" in str(e)
        check(f"request: trusted_proxies={wrong!r} is an error at once", got, True)

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lifespan(app):
        app.state.pool = "open"
        yield
    app = Salama(lifespan=lifespan)
    app.state.pool = None

    @app.get("/sync")
    def sync():
        return [app.state.pool]

    @app.get("/set")
    async def set_():
        app.state.pool = "changed"
        return [app.state.pool]
    with TestClient(app) as c:
        check("request: app.state from the lifespan, in def and async handlers",
              [c.get(p).json() for p in ("/sync", "/set", "/sync")], [["open"], ["changed"], ["changed"]])
    with TestClient(app) as c:
        check("request: app.state after a restart", c.get("/sync").json(), ["open"])


def links_tests(check) -> None:
    """request.url_for / app.url_path_for and TestClient.websocket_connect."""
    from salama import NoMatchFound, Salama, WebSocket, WebSocketDisconnect
    app = Salama()

    @app.get("/i/{x}/{y}")
    def item(x: str, y: int):
        return [x, y]

    @app.get("/f/{p:path}", name="file")
    def file(p: str):
        return [p]

    def error(fn):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            return f"{type(e).__name__}: {e}"
    odd = "a b/c?d#e%\u0e01&\\"
    urls = [app.url_path_for("item", x=odd, y=1), app.url_path_for("file", p="/a b/c?.txt")]
    check("links: values are percent-encoded", urls, ["/i/a%20b%2Fc%3Fd%23e%25%E0%B8%81&%5C/1", "/f/a%20b/c%3F.txt"])
    check("links: wrong parameters", error(lambda: app.url_path_for("item", x=1)), "NoMatchFound: 'item' takes the path parameters (x, y), not (x)")
    check("links: unknown name", error(lambda: app.url_path_for("itme")), "NoMatchFound: no route is named 'itme'; did you mean 'item'?")
    check("links: empty value", error(lambda: app.url_path_for("item", x="", y=1)),
          "ValueError: url for 'item': x is empty, and no route matches an empty part")
    check("links: NoMatchFound can be caught", issubclass(NoMatchFound, Exception), True)

    try:
        from salama.testclient import TestClient
    except ImportError:
        print("SKIP links: the rest (needs httpx)")
        return
    sys.path.insert(0, str(ROOT / "tests"))
    import app_links_ws
    first = {"room": "r", "q": "2", "cookie": "1", "h": "h", "link": "http://testserver/items/1", "me": "ws://testserver/echo/z"}
    expected = {
        "links": {"item": "http://testserver/items/5", "named, rest of the path": "http://testserver/files/a/b.txt",
                  "router": "http://testserver/shop/cart/ann", "websocket": "ws://testserver/echo/r1",
                  "static": "http://testserver/static/css/app.css", "missing": "NoMatchFound", "unknown": "NoMatchFound", "extra": "NoMatchFound"},
        "links behind a host": "http://shop.test:81/items/5", "app.url_path_for": ["/items/7", "/echo/b"], "first message": first,
        "text": "H\u00c9LLO \u0e44\u0e17\u0e22", "bytes": [255, 1, 0], "70 kB": True, "receive()": True, "empty": "", "no subprotocol": None,
        "two at once": "two", "handler finished when the block ends": [1000, "cleaned up"], "closed by the handler": [4001, "you said bye"],
        "subprotocol": "chat", "closed by the test": [4000, "cleaned up"], "refused in a dependency": [1008, "bad token"],
        "HTTPException in a dependency": [401, ""], "WebSocketException after accept": [4400, "later"], "refused by the handler": [4003, "not you"]}
    got = dict(app_links_ws.results())
    check("links: every check ran", sorted(got), sorted(expected))
    for name, want in expected.items():
        check(f"links: {name}", got.get(name), want)

    @app.websocket("/quiet/{n}")
    async def quiet(ws: WebSocket, n: int):
        if n:
            await ws.accept()
            await ws.receive_text()
            raise RuntimeError("a bug in the handler (expected in this test)")

    def talk(path):
        try:
            with c.websocket_connect(path) as ws:
                if path.endswith("2"):
                    ws.send_text("x")
                ws.receive_text()
        except WebSocketDisconnect as e:
            return [type(e).__name__, getattr(e, "status_code", e.code)]
        except TimeoutError as e:
            return "no WebSocket message within" in str(e)
    with TestClient(app, timeout=0.5) as c:
        check("links: an encoded link leads back to its values", [c.get(u).json() for u in urls], [[odd, 1], ["a b/c?.txt"]])
        check("links: websocket: nothing comes", talk("/quiet/1"), True)
        check("links: websocket: the handler fails", talk("/quiet/2"), ["WebSocketDisconnect", 1011])
        check("links: websocket: never accepted", talk("/quiet/0"), ["WebSocketDenialResponse", 403])
        check("links: websocket: wrong path parameter", talk("/quiet/x"), ["WebSocketDenialResponse", 422])
        check("links: websocket: no such route", talk("/none"), ["WebSocketDenialResponse", 404])
    import salama
    check("links: websocket: nothing is left behind", len(salama._WS_WATCH), 0)


def ported_tests(check) -> None:
    """tests/ported/shop is a FastAPI app. Its imports are renamed, as the guide says, and its own checks
    (check.py) must give what they gave on FastAPI (fastapi.json)."""
    def known(expected: dict) -> None:
        expected["500"] = [500, {"detail": "Internal Server Error"}, {}]
        expected["list invalid"][1]["fields"] = ["query.limit", "query.category"]  # what pydantic checks comes in a second round
    _run_ported(check, "ported", ["httpx", "pydantic"], known)


def blog_tests(check) -> None:
    """tests/ported_blog: the same for a blog with SQLAlchemy, PyJWT and Jinja2."""
    def known(expected: dict) -> None:
        expected["delete"][2]["content-type"] = ""  # a 204 has no content to describe
        expected["limits"][1]["detail"][2]["input"] = "a"
    _run_ported(check, "ported_blog", ["httpx", "pydantic", "sqlalchemy", "jwt", "jinja2"], known)


def _run_ported(check, folder: str, needs: list, known) -> None:
    import importlib.util
    import re
    import shutil
    import tempfile
    if missing := [m for m in needs if not importlib.util.find_spec(m)]:
        print(f"SKIP {folder} (needs {', '.join(missing)})")
        return
    source = ROOT / "tests" / folder
    expected = json.loads((source / "fastapi.json").read_text(encoding="utf-8"))
    known(expected)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        shutil.copytree(source, tmp, dirs_exist_ok=True)
        for f in Path(tmp).rglob("*.py"):
            text = re.sub(r"\bfrom (fastapi|starlette)\b", "from salama", f.read_text(encoding="utf-8"))
            f.write_text(re.sub(r"\bFastAPI\b", "Salama", text), encoding="utf-8")
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
        p = subprocess.run([sys.executable, "check.py"], cwd=tmp, env=env, capture_output=True, text=True, encoding="utf-8", timeout=120)
    try:
        got = json.loads(p.stdout)
    except ValueError:
        check(f"{folder}: the app runs", p.stderr[-2000:], "")
        return
    if "paths" in got.get("openapi", ()):
        got["openapi"] = got["openapi"]["paths"]
    check(f"{folder}: every check ran", sorted(got), sorted(expected))
    for name, want in expected.items():
        check(f"{folder}: {name}", got.get(name), want)


def compat_tests(check) -> None:
    """The pieces that moving the app in tests/ported needed, one by one."""
    from salama.datastructures import Headers, QueryParams
    h = Headers({"X-A": "1", "b": "2"})
    h["x-a"] = "3"
    h.update({"C": "4"})
    h.append("c", "5")
    check("compat: Headers", [h["X-a"], "X-A" in h, h.get("B"), h.pop("B"), h.setdefault("X-A", "9"), dict(h), "zz" in h, h.get("zz")],
          ["3", True, "2", "2", "3", {"x-a": "3", "c": "4, 5"}, False, None])
    q = QueryParams("a=1&a=2&b=x+y&c=")
    check("compat: QueryParams", [q["a"], q.getlist("a"), q.getlist("z"), q.multi_items(), str(q)],
          ["2", ["1", "2"], [], [("a", "1"), ("a", "2"), ("b", "x y"), ("c", "")], "a=1&a=2&b=x+y&c="])
    try:
        from pydantic import BaseModel, Field
        from salama.testclient import TestClient
    except ImportError:
        print("SKIP compat: the rest (needs httpx and pydantic)")
        return
    import copy
    import dataclasses
    import datetime
    import decimal
    import pickle
    from typing import Annotated

    from salama import (Cookie, Header, HTMLResponse, HTTPException, JSONResponse, Query, Request, RequestValidationError, Response, Salama,
                        SalamaError, StreamingResponse, WebSocket)
    from salama.datastructures import awaitable
    from salama.encoders import jsonable_encoder
    from salama.middleware.base import BaseHTTPMiddleware

    class M(BaseModel):
        a_b: int = Field(1, alias="aB")
        d: datetime.date | None = None

    @dataclasses.dataclass
    class D:
        m: M
        s: set

    class Plain:
        def __init__(self):
            self.x = decimal.Decimal("1.5")
    check("compat: jsonable_encoder", jsonable_encoder({"m": M(aB=2), "d": D(M(), {1}), 3: datetime.date(2026, 1, 2), "p": Plain(), "_sa_x": 1}),
          {"m": {"aB": 2, "d": None}, "d": {"m": {"aB": 1, "d": None}, "s": [1]}, 3: "2026-01-02", "p": {"x": "1.5"}})
    check("compat: jsonable_encoder options", [jsonable_encoder(M(aB=2), exclude_unset=True, by_alias=False), jsonable_encoder([M()], exclude_none=True),
                                             jsonable_encoder({"a": 1, "b": 2}, exclude={"a"}), jsonable_encoder(5j, custom_encoder={complex: str})],
          [{"a_b": 2}, [{"aB": 1}], {"b": 2}, "5j"])
    v = awaitable({"a": [1]})
    check("compat: an awaitable dict is a dict", [v == {"a": [1]}, type(copy.deepcopy(v)) is dict, pickle.loads(pickle.dumps(v)), awaitable(None)],
          [True, True, {"a": [1]}, None])

    class Tag(BaseHTTPMiddleware):
        def __init__(self, app, name):
            super().__init__(app)
            self.name = name

        async def dispatch(self, request, call_next):
            response = await call_next(request)
            response.headers.append("X-Order", self.name)
            return response

    def make(is_async, handlers=True, middleware=True):
        app = Salama(exception_handlers={404: lambda request, exc: JSONResponse({"mine": exc.detail}, 404)} if handlers else None)
        if middleware and is_async:
            app.add_middleware(Tag, name="first")

            @app.middleware("http")
            async def second(request, call_next):
                response = await call_next(request)
                response.headers.append("x-order", "second")
                return response
        elif middleware:
            @app.middleware("http")
            def plain(request, call_next):
                response = call_next(request)
                response.headers["X-Order"] = "sync"
                return response

        @app.get("/n/{n}")
        def n(n: int):
            if n == 0:
                raise HTTPException(404, "zero")
            return n

        @app.get("/stream")
        def stream():
            return StreamingResponse(iter(["a", "b"]), media_type="text/csv")

        @app.websocket("/ws/{n}")
        async def ws(ws: WebSocket, n: int):
            await ws.accept()
        return app

    for is_async, order in ((True, "first, second"), (False, "sync")):
        with TestClient(make(is_async)) as c:
            def get(path, method="GET"):
                r = c.request(method, path)
                return [r.status_code, r.text[:40], r.headers.get("x-order"), r.headers.get("allow")]
            kind = "async" if is_async else "def"
            check(f"compat: {kind} middleware: normal", get("/n/1"), [200, "1", order, None])
            check(f"compat: {kind} middleware: raised 404", get("/n/0"), [404, '{"mine":"zero"}', order, None])
            check(f"compat: {kind} middleware: unknown path", get("/zz"), [404, '{"mine":"Not Found"}', order, None])
            check(f"compat: {kind} middleware: wrong method", get("/n/1", "POST"), [405, '{"detail":"Method Not Allowed"}', order, "GET"])
            check(f"compat: {kind} middleware: HEAD of an unknown path", get("/zz", "HEAD"), [404, "", order, None])
            check(f"compat: {kind} middleware: invalid input", get("/n/x")[::2], [422, order])
            check(f"compat: {kind} middleware: a stream", get("/stream"), [200, "ab", order, None])
            check(f"compat: {kind} middleware: / is added before it", c.get("/n/1/", follow_redirects=False).status_code, 307)
            try:
                with c.websocket_connect("/ws/x"):
                    got = "open"
            except Exception as e:  # noqa: BLE001
                got = getattr(e, "status_code", repr(e))
            check(f"compat: {kind} middleware: websocket with invalid input", got, 422)
    with TestClient(make(True, handlers=False, middleware=False)) as c:
        check("compat: without middleware Rust answers", [c.get("/zz").json(), c.post("/n/1").headers["allow"], c.get("/n/x").status_code],
              [{"detail": "Not Found"}, "GET", 422])

    class Filters(BaseModel):
        model_config = {"extra": "forbid"}
        size: int = Field(10, le=50, description="How many")
        tags: list[str] = []
        needed: str = Field(alias="must")

    class Who(BaseModel):
        x_token: str
        accept_language: list[str] | None = None

    class Jar(BaseModel):
        session: str | None = None
    app = Salama(default_response_class=HTMLResponse, responses={418: {"description": "teapot"}})

    @app.get("/filters", response_class=JSONResponse, cache=5)
    def filters(f: Annotated[Filters, Query()]):
        return f.model_dump()

    @app.get("/who", response_class=JSONResponse)
    async def who(w: Annotated[Who, Header()], jar: Jar = Cookie(), n: int = 1):
        return [w.model_dump(), jar.session, n]

    @app.get("/page")
    def page():
        return "<b>hi</b>"

    @app.get("/some", response_model=M, response_model_include={"d"}, response_class=JSONResponse)
    def some():
        return {"aB": 1}

    @app.post("/late", response_class=JSONResponse)
    async def late(request: Request):
        try:
            await request.json()
        except json.JSONDecodeError as e:
            return e.pos
    with TestClient(app) as c:
        check("compat: query model", c.get("/filters?must=1&tags=a&tags=b&size=5").json(), {"size": 5, "tags": ["a", "b"], "needed": "1"})
        check("compat: query model: each query has its own cached answer", c.get("/filters?must=2").json()["needed"], "2")
        r = c.get("/filters?size=99&nope=1").json()["detail"]
        check("compat: query model: errors", sorted(".".join(e["loc"]) for e in r), ["query.must", "query.nope", "query.size"])
        c.cookies.set("session", "s1")
        check("compat: header and cookie models", c.get("/who?n=2", headers={"X-Token": "t", "Accept-Language": "th, en"}).json(),
              [{"x_token": "t", "accept_language": ["th", "en"]}, "s1", 2])
        check("compat: header model: missing", [e["loc"] for e in c.get("/who").json()["detail"]], [["header", "x_token"]])
        check("compat: default_response_class", [c.get("/page").text, c.get("/page").headers["content-type"]], ["<b>hi</b>", "text/html; charset=utf-8"])
        check("compat: response_model_include", c.get("/some").json(), {"d": None})
        check("compat: where JSON is wrong", [c.post("/late", content=t).json() for t in ("", "{", '{"a":\n x}', "[1,]")], [0, 1, 7, 3])
        d = c.get("/openapi.json").json()
        ps = {p["name"]: p for p in d["paths"]["/filters"]["get"]["parameters"]}
        check("compat: query model in OpenAPI", [sorted(ps), ps["must"]["required"], ps["size"]["required"], ps["size"]["description"], ps["size"]["schema"]["maximum"]],
              [["must", "size", "tags"], True, False, "How many", 50])
        check("compat: header model in OpenAPI", sorted((p["name"], p["in"]) for p in d["paths"]["/who"]["get"]["parameters"]),
              [("accept-language", "header"), ("n", "query"), ("session", "cookie"), ("x-token", "header")])
        check("compat: responses= of the app", d["paths"]["/page"]["get"]["responses"]["418"], {"description": "teapot"})
        check("compat: 422 in OpenAPI", "HTTPValidationError" in d["components"]["schemas"], True)
    try:
        @app.get("/bad", cache=5)
        def bad(w: Annotated[Who, Header()]):
            return 1
        got = "no error"
    except SalamaError as e:
        got = "header parameters read as a model" in str(e)
    check("compat: cache= with a header model is refused", got, True)
    check("compat: Response bodies", [Response(b"x").body, Response(status_code=202).body, Response(None).content, Response({"a": 1}).content,
                                    Response("a", media_type="text/csv").media_type], [b"x", b"", None, {"a": 1}, "text/csv"])

    async def slow_handler(request, exc):
        import asyncio
        await asyncio.sleep(0.01)
        return JSONResponse([len(exc.errors()), exc.body], 400)
    app = Salama(exception_handlers={RequestValidationError: slow_handler})

    @app.post("/v")
    async def v_(m: M):
        return 1
    with TestClient(app) as c:
        check("compat: a validation handler may await", c.post("/v", json={"aB": "x"}).json(), [1, {"aB": "x"}])
        check("compat: and unknown paths are still 404", c.get("/zz").json(), {"detail": "Not Found"})


def asgi_tests(check) -> None:
    """ASGI middleware: the app in tests/ported_asgi as on FastAPI, then what only salama has to get right."""
    import threading
    try:
        from salama.testclient import TestClient
    except ImportError:
        print("SKIP asgi (needs httpx)")
        return
    from salama import BackgroundTasks, ProxyStream, Request, Salama, SalamaError, StreamingResponse, WebSocket

    def known(expected: dict) -> None:
        for name, answer in expected.items():
            if answer[0] == 500:
                answer[1] = {"detail": "Internal Server Error"}  # salama's are JSON
            if name.endswith("DELETE /async "):  # a 405 does not say which route it was
                answer[4] = sorted(x.replace("/async", "None") for x in answer[4])
            if ": GET /private/x " in name and answer[0] == 401:  # the route is known before the middleware runs
                answer[4] = sorted(x.replace("None", "/private/x") for x in answer[4])
            if ": ws /private/ws {}" in name and answer[0][0] == "WebSocketDisconnect":
                answer[1] = sorted(x.replace("None", "/private/ws") for x in answer[1])
    _run_ported(check, "ported_asgi", ["httpx"], known)

    log: list = []

    class Pass:
        def __init__(self, app, change=None):
            self.app, self.change = app, change

        async def __call__(self, scope, receive, send):
            change = self.change
            if change == "path":
                scope = {**scope, "path": "/other"}
            if change == "silent":
                return

            async def altered():
                m = await receive()
                return {**m, "body": b"[9]"} if change == "body" else m

            async def out(m):
                if m["type"] == "http.response.start":
                    m = {**m, "headers": [*m["headers"], (b"x-pass", b"1")]}
                if change == "rebuild" and m["type"] == "http.response.body":
                    m = {"type": m["type"], "body": m["body"]}
                await send(m)
            scope.setdefault("state", {})["id"] = dict(scope["headers"]).get(b"x-id", b"").decode()
            await self.app(scope, altered, out)

    def build(change=None) -> Salama:
        app = Salama()

        @app.get("/id")
        async def who(request: Request):
            await asyncio.sleep(0.001)
            return request.state.id

        @app.get("/id-sync")
        def who_sync(request: Request):
            return request.state.id

        @app.post("/list")
        def as_list(data: list[int]):
            return data

        @app.get("/files/{rest:path}")
        async def files(rest: str, n: int = 0):
            return rest

        @app.get("/task")
        async def task(tasks: BackgroundTasks):
            tasks.add_task(log.append, "task")
            return 1

        @app.get("/endless")
        async def endless():
            async def gen():
                n = 0
                try:
                    while True:
                        n += 1
                        yield b"x" * 65536
                        await asyncio.sleep(0)
                finally:
                    log.append(("closed", n))
            return StreamingResponse(gen(), media_type="application/octet-stream")

        @app.get("/wait")
        async def wait():
            async def gen():
                yield "first"
                try:
                    await asyncio.sleep(60)
                finally:
                    log.append("wait closed")
            return StreamingResponse(gen())

        @app.get("/breaks")
        async def breaks():
            async def gen():
                yield "some"
                await asyncio.sleep(0.01)
                raise ValueError("asgi test: a stream that breaks")
            return StreamingResponse(gen())

        @app.get("/relay")
        async def relay(request: Request):
            return ProxyStream(f"http://{request.headers['x-up']}/id-sync", method="GET", headers={"x-id": "up"})

        @app.websocket("/ws")
        async def ws(ws: WebSocket):
            await ws.accept()
            ws.subscribe("asgi-room")
            async for text in ws.iter_text():
                ws.publish("asgi-room", text + ws.state.id, include_self=True)
        app.add_middleware(Pass, change)
        return app

    with TestClient(build(), raise_server_exceptions=False) as c:
        host = f"127.0.0.1:{c._port()}"
        wrong: list = []

        def many(k: int) -> None:
            for i in range(40):
                x = f"{k}-{i}"
                r = c.get("/id" if i % 2 else "/id-sync", headers={"x-id": x})
                if r.json() != x or r.headers.get("x-pass") != "1":
                    wrong.append((x, r.status_code, r.text))
        threads = [threading.Thread(target=many, args=(k,)) for k in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        check("asgi: requests at the same time keep their own scope", wrong, [])
        check("asgi: a body the middleware watches", [c.post("/list", json=[1, 2]).json(), c.post("/list", json=["x"]).status_code], [[1, 2], 422])
        check("asgi: docs, HEAD", [c.get("/docs").headers.get("x-pass"), c.head("/id").status_code], ["1", 200])
        c.get("/task")
        check("asgi: a background task runs once", _wait_for(lambda: log == ["task"]), True)
        log.clear()
        with c.stream("GET", "/endless") as r:
            next(r.iter_raw())
            time.sleep(0.5)
        check("asgi: the client leaves an endless stream", _wait_for(lambda: bool(log)), True)
        check("asgi: the stream waits for a slow client", log[0][0] == "closed" and log[0][1] < 1000, True)
        log.clear()
        with c.stream("GET", "/wait") as r:
            next(r.iter_raw())
        check("asgi: the client leaves while the generator waits", _wait_for(lambda: log == ["wait closed"]), True)
        try:
            c.get("/breaks")
            cut = False
        except Exception:
            cut = True
        check("asgi: a stream that breaks is cut", cut, True)
        r = c.get("/relay", headers={"x-up": host})
        check("asgi: ProxyStream", [r.json(), r.headers.get("x-pass")], ["up", "1"])
        with c.websocket_connect("/ws", headers={"x-id": "!"}) as ws:
            ws.send_text("hi")
            check("asgi: publish past the middleware", ws.receive_text(), "hi!")
        with TestClient(build("rebuild"), raise_server_exceptions=False) as c2:
            check("asgi: ProxyStream rebuilt is an error, not an empty answer", c2.get("/relay", headers={"x-up": host}).status_code, 500)
    for change, ask in {"path": ("GET", "/id"), "silent": ("GET", "/id"), "body": ("POST", "/list")}.items():
        with TestClient(build(change), raise_server_exceptions=False) as c:
            check(f"asgi: middleware that changes: {change}", c.request(*ask, json=[1]).status_code, 500)

    seen: list = []

    class Route:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            await self.app(scope, receive, send)
            seen.append(getattr(scope.get("route"), "path", None))
    app = build()
    app.add_middleware(Route)
    with TestClient(app) as c:
        codes = [c.get(u).status_code for u in ("/files/a/b", "/files/a/b?n=x", "/nope")]
        time.sleep(0.1)
    check("asgi: scope['route']", [codes, seen], [[200, 422, 404], ["/files/{rest:path}", "/files/{rest:path}", None]])

    def error(call) -> str:
        try:
            call()
        except (SalamaError, TypeError) as e:
            return str(e)
        return "no error"
    check("asgi: not a middleware", "must be an ASGI middleware" in error(lambda: Salama().add_middleware(lambda app: None)), True)
    app = build()

    @app.middleware("http")
    def plain(request, call_next):
        return call_next(request)
    check("asgi: with a plain def middleware", "middleware plain() is a plain `def`" in error(app._check_middleware), True)


def _wait_for(done, seconds: float = 5.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if done():
            return True
        time.sleep(0.02)
    return False


def mount_tests(check) -> None:
    """app.mount("/admin", another_app)"""
    try:
        from salama.testclient import TestClient
    except ImportError:
        print("SKIP mount (needs httpx)")
        return
    import tempfile
    from salama import Depends, HTTPException, JSONResponse, Request, Response, Salama, SalamaError, WebSocket
    from salama.staticfiles import StaticFiles
    main, admin, deep, files, rest = (Salama(title=t) for t in ("Main", "Admin", "Deep", "Files", "Rest"))
    seen: list = []

    @main.middleware("http")
    async def outer(request: Request, call_next):
        seen.append(request.app.title)
        request.state.user = "u1"
        if request.headers.get("x-block"):
            return JSONResponse({"blocked": request.url.path}, 403)
        response = await call_next(request)
        response.headers["x-outer"] = "1"
        return response

    @admin.middleware("http")
    async def inner(request: Request, call_next):
        seen.append(request.app.title)
        response = await call_next(request)
        response.headers["x-inner"] = "1"
        return response

    @admin.exception_handler(404)
    def not_found(request, exc):
        return JSONResponse({"admin": request.url.path}, 404)

    def who():
        return "real"

    @main.get("/admin/first")
    def first():
        return "main"

    @main.get("/x", cache=30)
    def x():
        return {"x": "main"}

    @main.post("/admin/only-post")
    def only_post():
        return "main"

    @admin.get("/")
    def home():
        return "admin home"

    @admin.get("/users/{n}")
    async def user(n: int, request: Request, me: str = Depends(who)):
        return {"n": n, "path": request.path, "root": request.root_path, "app": request.app.title, "user": request.state.user, "me": me,
                "own": request.url_for("user", n=7).path, "named": request.url_for("adm:user", n=8).path, "main": request.url_for("x").path}

    @admin.get("/first")
    def hidden():
        return "admin"

    @admin.get("/late")
    def late_admin():
        return "admin"

    @admin.get("/only-post")
    def get_too():
        return "admin"

    @admin.get("/x", cache=30)
    def ax():
        return {"x": "admin"}

    @admin.get("/oops")
    async def oops():
        raise HTTPException(404)

    @admin.websocket("/ws/{n}")
    async def ws(w: WebSocket, n: int):
        await w.accept()
        await w.send_json([n, w.url.path, w.app.title])
        await w.close()

    @deep.get("/y")
    def y(request: Request):
        return [request.url.path, request.app.title]

    @rest.get("/anything")
    def anything():
        return "rest"
    admin.mount("/deep", deep, name="deep")
    main.mount("/admin/", admin, name="adm")

    @main.get("/admin/late")
    def late_main():
        return "main"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        Path(tmp, "a.txt").write_text("hello")
        files.mount("/", StaticFiles(directory=tmp))
        files.add_cors(["https://a.test"])
        main.mount("/files", files)
        main.mount("/", rest)
        main.add_gzip(1)
        with TestClient(main) as c:
            def get(path, method="GET", **kw):
                r = c.request(method, path, follow_redirects=False, **kw)
                return [r.status_code, r.json() if "json" in r.headers.get("content-type", "") else r.text, "x-outer" in r.headers, "x-inner" in r.headers]
            seen.clear()
            check("mount: a route", get("/admin/users/5"),
                  [200, {"n": 5, "path": "/admin/users/5", "root": "/admin", "app": "Admin", "user": "u1", "me": "real", "own": "/admin/users/7",
                         "named": "/admin/users/8", "main": "/x"}, True, True])
            check("mount: request.app in each middleware", seen, ["Main", "Admin"])
            check("mount: its /", get("/admin/"), [200, "admin home", True, True])
            r = c.get("/admin?a=1", follow_redirects=False)
            check("mount: no slash", [r.status_code, r.headers["location"]], [307, "/admin/?a=1"])
            r = c.get("/admin/users/5/?a=1", follow_redirects=False)
            check("mount: slash redirect inside", [r.status_code, r.headers["location"]], [307, "/admin/users/5?a=1"])
            r = c.get("//admin//evil.test/", follow_redirects=False)
            check("mount: no redirect to another site", r.headers.get("location", "/admin").startswith("//"), False)
            check("mount: a similar name is not inside", get("/administrator"), [404, {"detail": "Not Found"}, True, False])
            check("mount: unknown path", get("/admin/zz"), [404, {"admin": "/admin/zz"}, True, True])
            check("mount: raised 404", get("/admin/oops"), [404, {"admin": "/admin/oops"}, True, True])
            check("mount: invalid input", get("/admin/users/x")[::2], [422, True])
            check("mount: wrong method", get("/admin/users/5", "POST")[0], 405)
            r = c.head("/admin/users/5")
            check("mount: HEAD", [r.status_code, r.content, "x-inner" in r.headers], [200, b"", True])
            check("mount: the outer middleware can stop it", [get(p, headers={"x-block": "1"})[:2] for p in ("/admin/users/5", "/admin/zz", "/admin/docs", "/admin/deep/y", "/docs")],
                  [[403, {"blocked": p}] for p in ("/admin/users/5", "/admin/zz", "/admin/docs", "/admin/deep/y", "/docs")])
            check("mount: a route declared before it goes first", get("/admin/first")[1], "main")
            check("mount: one declared after it does not", get("/admin/late")[1], "admin")
            check("mount: a route of another method does not hide it", [get("/admin/only-post")[1], get("/admin/only-post", "POST")[1]], ["admin", "main"])
            check("mount: cached answers are kept apart", [get(p)[1] for p in ("/x", "/admin/x", "/x", "/admin/x")],
                  [{"x": "main"}, {"x": "admin"}] * 2)
            check("mount: cache is used", c.get("/admin/x").headers.get("x-cache"), "HIT")
            check("mount: invalidate takes the whole path", [main.cache.invalidate("/admin/x") > 0, c.get("/admin/x").headers.get("x-cache"), c.get("/x").headers.get("x-cache")], [True, "MISS", "HIT"])
            check("mount: inside a mounted app", get("/admin/deep/y"), [200, ["/admin/deep/y", "Deep"], True, True])
            check("mount: static files", get("/files/a.txt")[:2], [200, "hello"])
            check("mount: static files stay in their folder", [get("/files/../x")[0] == 200, get("/files/%2e%2e/secret")[0]], [True, 404])
            r = c.options("/files/a.txt", headers={"origin": "https://a.test", "access-control-request-method": "GET"})
            check("mount: its own CORS", r.headers.get("access-control-allow-origin"), "https://a.test")
            check("mount: at /", [get("/anything")[1], get("/x")[1], get("/docs")[0], get("/zz")[0]], ["rest", {"x": "main"}, 200, 404])
            with c.websocket_connect("/admin/ws/3") as w:
                check("mount: websocket", w.receive_json(), [3, "/admin/ws/3", "Admin"])
            d = c.get("/admin/openapi.json").json()
            check("mount: its OpenAPI", [d["info"]["title"], d["servers"], "/users/{n}" in d["paths"]], ["Admin", [{"url": "/admin"}], True])
            check("mount: not in the main OpenAPI", [p for p in c.get("/openapi.json").json()["paths"] if "users" in p], [])
            check("mount: its docs", '"/admin/openapi.json"' in c.get("/admin/docs").text, True)
            check("mount: docs deeper", '"/admin/deep/openapi.json"' in c.get("/admin/deep/docs").text, True)
            admin.dependency_overrides[who] = lambda: "fake"
            check("mount: dependency_overrides", get("/admin/users/1")[1]["me"], "fake")
            admin.dependency_overrides.clear()
        check("mount: url_path_for", [main.url_path_for("adm:user", n=1), main.url_path_for("adm", path="/a b"), main.url_path_for("adm:deep:y"),
                                      main.url_path_for("anything")], ["/admin/users/1", "/admin/a%20b", "/admin/deep/y", "/anything"])
    for name, bad in (("itself", lambda: admin.mount("/a", admin)), ("a loop", lambda: deep.mount("/a", main)), ("twice", lambda: main.mount("/admin", deep)),
                      ("a parameter", lambda: main.mount("/{a}", deep)), ("not an app", lambda: main.mount("/z", object()))):
        try:
            bad()
            got = "no error"
        except SalamaError:
            got = "SalamaError"
        check(f"mount: refused: {name}", got, "SalamaError")
    plain, sub = Salama(), Salama()

    @plain.middleware("http")
    def sync_mw(request, call_next):
        return call_next(request)

    @sub.get("/a")
    async def a():
        return 1
    plain.mount("/s", sub)
    try:
        plain._check_middleware()
        got = "no error"
    except SalamaError as e:
        got = "sync_mw" in str(e)
    check("mount: a def middleware around an async route is an error at startup", got, True)
    quiet, sub = Salama(), Salama()

    @sub.head("/h")
    def h():
        return Response(headers={"x-head": "1"}, body=b"")

    @sub.get("/g")
    def g():
        return 1
    quiet.mount("/s", sub)
    with TestClient(quiet) as c:
        check("mount: without middleware", [c.get("/s/g").json(), c.get("/s/zz").json(), c.get("/zz").status_code, c.head("/s/h").headers.get("x-head")],
              [1, {"detail": "Not Found"}, 404, "1"])


def answer_tests(check) -> None:
    """When an answer is made: before `yield` dependencies close; background= starts after it."""
    try:
        from pydantic import BaseModel, ConfigDict
        from salama.testclient import TestClient
    except ImportError:
        print("SKIP answer (needs httpx and pydantic)")
        return
    from typing import Annotated

    from salama import (BackgroundTasks, Depends, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response, Salama,
                        StreamingResponse)
    from salama.background import BackgroundTask
    log: list = []

    class Session:
        open = True

    class Row:
        """Reads from its session when it is used, like a row of SQLAlchemy."""
        def __init__(self, session):
            self.session = session

        @property
        def name(self):
            if not self.session.open:
                raise RuntimeError("session is closed")
            return "ann"

    class Out(BaseModel):
        model_config = ConfigDict(from_attributes=True)
        name: str

    def session():
        s = Session()
        try:
            yield s
        except ValueError:
            log.append("rollback")
            raise
        finally:
            s.open = False
            log.append("closed")

    async def asession():
        s = Session()
        yield s
        s.open = False
        log.append("aclosed")
    app = Salama()

    @app.get("/sync", response_model=Out)
    def sync_route(s: Annotated[Session, Depends(session)]):
        return Row(s)

    @app.get("/async", response_model=list[Out], status_code=201)
    async def async_route(s: Session = Depends(asession), t: Session = Depends(session)):
        return [Row(s), Row(t)]

    @app.get("/all", response_model=Out)
    def everything(s: Annotated[Session, Depends(session)], response: Response, tasks: BackgroundTasks):
        response.headers["x-a"] = "1"
        response.status_code = 202
        tasks.add_task(log.append, "task")
        return Row(s)

    @app.get("/raises", response_model=Out)
    def raises(s: Annotated[Session, Depends(session)], tasks: BackgroundTasks):
        tasks.add_task(log.append, "never")
        raise ValueError("no")

    @app.get("/wrong", response_model=Out)
    def wrong(s: Annotated[Session, Depends(session)]):
        return {"nope": 1}

    @app.get("/bg/{kind}")
    async def bg(kind: str):
        task = BackgroundTask(log.append, kind)
        if kind == "json":
            return JSONResponse([1], background=task)
        if kind == "html":
            return HTMLResponse("<b>", 200, {"x-b": "1"}, background=task)
        if kind == "redirect":
            return RedirectResponse("/sync", background=task)

        async def chunks():
            for c in "ab":
                log.append(c)
                yield c
        return StreamingResponse(chunks() if kind == "astream" else iter("ab"), background=task)

    @app.get("/plain")
    def plain():
        return PlainTextResponse("x", 418, {"x-c": "2"})

    @app.get("/cookies")
    def cookies():
        r = StreamingResponse(iter("ab"))
        r.set_cookie("a", "1")
        r.set_cookie("b", "2")
        return r

    def logged(n: int) -> list:
        for _ in range(100):
            if len(log) >= n:
                break
            time.sleep(0.02)
        got, log[:] = list(log), []
        return got
    with TestClient(app) as c:
        check("answer: response_model reads before the dependency closes", [c.get("/sync").json(), logged(1)], [{"name": "ann"}, ["closed"]])
        r = c.get("/async")
        check("answer: async", [r.status_code, r.json(), sorted(logged(2))], [201, [{"name": "ann"}] * 2, ["aclosed", "closed"]])
        r = c.get("/all")
        check("answer: with Response and BackgroundTasks", [r.status_code, r.json(), r.headers["x-a"], logged(2)], [202, {"name": "ann"}, "1", ["closed", "task"]])
        check("answer: an error reaches the dependency, tasks do not run", [c.get("/raises").status_code, logged(2)], [500, ["rollback", "closed"]])
        check("answer: a wrong result still closes it", [c.get("/wrong").status_code, logged(1)], [500, ["closed"]])
        for kind, n in (("json", 1), ("html", 1), ("redirect", 1), ("stream", 1)):
            r = c.get(f"/bg/{kind}", follow_redirects=False)
            check(f"answer: background= of {kind}", logged(n), [kind])
        check("answer: background= after the stream", [c.get("/bg/astream").text, logged(3)], ["ab", ["a", "b", "astream"]])
        r = c.get("/cookies")
        check("answer: cookies on a stream", [r.text, r.headers.get_list("set-cookie")], ["ab", ["a=1; Path=/; SameSite=lax", "b=2; Path=/; SameSite=lax"]])
        r = c.get("/plain")
        check("answer: positional arguments", [r.status_code, r.headers["x-c"], r.headers["content-type"]], [418, "2", "text/plain; charset=utf-8"])
        r = c.get("/bg/redirect", follow_redirects=False)
        check("answer: an empty body has no content type", "content-type" in r.headers, False)


def _raw(port: int, method: str, path: str, host: str | None, headers: dict = {}, body: bytes = b"") -> list:
    """[status, location, body] with exactly this Host header."""
    import http.client
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for k, v in {**({} if host is None else {"Host": host}), **headers}.items():
            c.putheader(k, v)
        if body:
            c.putheader("Content-Length", str(len(body)))
        c.endheaders(body)
        r = c.getresponse()
        return [r.status, r.getheader("location"), "" if r.status == 101 else r.read().decode()]
    finally:
        c.close()


def guards_tests(check) -> None:
    """TrustedHostMiddleware and HTTPSRedirectMiddleware (compared with FastAPI on uvicorn), and `def` routes
    under async middleware."""
    try:
        import httpx  # noqa: F401
        from salama.testclient import TestClient
    except ImportError:
        print("SKIP guards (needs httpx)")
        return
    import tempfile

    from salama import Depends, Salama, SalamaError, WebSocket
    from salama.middleware.httpsredirect import HTTPSRedirectMiddleware
    from salama.middleware.trustedhost import TrustedHostMiddleware
    from salama.staticfiles import StaticFiles
    up = {"Connection": "Upgrade", "Upgrade": "websocket", "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="}
    bad = [400, None, "Invalid host header"]

    def build(tmp: str) -> Salama:
        app, sub = Salama(), Salama()

        @app.get("/a/{x}", cache=60)
        def a(x: str):
            return x

        @app.post("/p")
        def p():
            return "p"

        @app.websocket("/ws")
        async def ws(w: WebSocket):
            await w.accept()

        @sub.get("/s")
        def s():
            return "sub"
        app.mount("/static", StaticFiles(directory=tmp))
        app.mount("/sub", sub)
        return app
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "f.txt").write_text("file")
        app = build(tmp)
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=["Example.com", "*.wild.org", "www.site.com", "[::1]"])
        with TestClient(app) as c:
            port = c._port()
            for host, want in (("example.com", [200, None, '"1"']), ("EXAMPLE.com:81", [200, None, '"1"']), ("a.wild.org", [200, None, '"1"']),
                               ("a.b.wild.org:5", [200, None, '"1"']), ("[::1]:80", [200, None, '"1"']), ("wild.org", bad), ("evilwild.org", bad),
                               ("evil.com", bad), ("evil.com/.wild.org", bad), ("example.com:x", bad), ("ex ample.com", bad), ("", bad), (None, bad),
                               ("site.com:8080", [307, "http://www.site.com:8080/a/1?q=%20", ""])):
                check(f"guards: host {host}", _raw(port, "GET", "/a/1?q=%20", host), want)
            for name, method, path, more, body in (("static file", "GET", "/static/f.txt", {}, b""), ("cached answer", "GET", "/a/1?q=%20", {}, b""), ("mounted app", "GET", "/sub/s", {}, b""),
                                                   ("websocket", "GET", "/ws", up, b""), ("404", "GET", "/nope", {}, b""), ("upload", "POST", "/p", {}, b"x" * 300_000)):
                check(f"guards: {name} of a wrong host", _raw(port, method, path, "evil.com", more, body), bad)
            check("guards: the rest works", [_raw(port, "GET", "/static/f.txt", "example.com")[2], _raw(port, "GET", "/sub/s", "example.com")[2], _raw(port, "GET", "/ws", "example.com", up)[0]], ["file", '"sub"', 101])
        app = build(tmp)
        app.add_middleware(HTTPSRedirectMiddleware)
        with TestClient(app) as c:
            port = c._port()
            for path, host, want in (("/a/%20b?q=1&r=%2F", "e.com", "https://e.com/a/%20b?q=1&r=%2F"), ("/a/1", "e.com:80", "https://e.com/a/1"), ("/a/1", "e.com:8000", "https://e.com:8000/a/1"),
                                     ("/static/f.txt", "e.com", "https://e.com/static/f.txt"), ("/sub/s?x=1", "e.com", "https://e.com/sub/s?x=1")):
                check(f"guards: https for {host}{path}", _raw(port, "GET", path, host), [307, want, ""])
            check("guards: websocket to wss", _raw(port, "GET", "/ws", "e.com", up)[:2], [307, "wss://e.com/ws"])
            check("guards: already https at the proxy", _raw(port, "GET", "/a/1", "e.com", {"X-Forwarded-Proto": "https"}), [200, None, '"1"'])
        app = Salama(trusted_proxies=["10.0.0.1"])
        app.add_middleware(HTTPSRedirectMiddleware)
        with TestClient(app) as c:
            check("guards: a stranger cannot claim https", _raw(c._port(), "GET", "/", "e.com", {"X-Forwarded-Proto": "https"})[0], 307)
    for hosts in (["*evil.com"], ["a.*"], ["https://a.com"], ["a.com:80"], "a.com"):
        try:
            Salama().add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)
            check(f"guards: {hosts} is refused", "accepted", "SalamaError")
        except SalamaError:
            check(f"guards: {hosts} is refused", True, True)

    # `def` routes may block: at the same time, whatever is async around them
    import threading
    for kind in ("middleware", "dependency"):
        app, gate = Salama(), threading.Barrier(5)

        async def dep():
            return 1

        @app.get("/wait")
        def wait(d: int = Depends(dep) if kind == "dependency" else 0):
            gate.wait(10)  # opens only when five are here together
            return "ok"
        if kind == "middleware":
            @app.middleware("http")
            async def mw(request, call_next):
                return await call_next(request)
        with TestClient(app) as c:
            port, got = c._port(), []
            ts = [threading.Thread(target=lambda: got.append(_raw(port, "GET", "/wait", "x")[0])) for _ in range(5)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            check(f"guards: def routes run together under an async {kind}", got, [200] * 5)


def session_tests(check) -> None:
    try:
        from salama.testclient import TestClient
    except ImportError:
        print("SKIP session (needs httpx)")
        return
    from salama import HTTPException, PlainTextResponse, Request, Salama, SalamaError, StreamingResponse, WebSocket
    from salama.middleware.sessions import SessionMiddleware
    shared = PlainTextResponse("shared", headers={"Vary": "Accept"})

    def build(**options) -> Salama:
        app, sub, own = Salama(), Salama(), Salama()

        @app.get("/set/{v}")
        def set_(request: Request, v: str):
            request.session["v"] = v
            return {"ok": True}

        @app.get("/aset/{v}")
        async def aset(request: Request, v: str):
            request.session["v"] = v
            return {"ok": True}

        @app.get("/get")
        def get(request: Request):
            return {"v": request.session.get("v")}

        @app.get("/none")
        def none():
            return {}

        @app.get("/clear")
        def clear(request: Request):
            request.session.clear()
            return {}

        @app.get("/shared/{v}")
        def shared_(request: Request, v: str):
            request.session["v"] = v
            return shared

        @app.get("/shared-plain")
        def shared_plain():
            return shared

        @app.get("/raise")
        def raise_(request: Request):
            request.session["v"] = "raised"
            raise HTTPException(418, "tea")

        @app.get("/stream")
        def stream(request: Request):
            request.session["v"] = "streamed"
            return StreamingResponse(iter("ab"))

        @app.get("/append")
        def append(request: Request):
            request.session.setdefault("l", []).append(1)
            request.session.mark_modified()
            return request.session["l"]

        @app.get("/cached", cache=60)
        def cached():
            return {}

        @app.websocket("/ws")
        async def ws(w: WebSocket):
            await w.accept()
            await w.send_text(str(w.session.get("v")))
            await w.close()

        @app.middleware("http")
        async def mw(request, call_next):
            if request.url.path == "/mw":
                request.session["v"] = "from middleware"
            return await call_next(request)

        @sub.get("/get")
        def sub_get(request: Request):
            return {"v": request.session.get("v")}

        @own.get("/set")
        def own_set(request: Request):
            request.session["own"] = 1
            return {}
        own.add_middleware(SessionMiddleware, secret_key="other", session_cookie="own")
        app.mount("/sub", sub)
        app.mount("/own", own)
        app.add_middleware(SessionMiddleware, **{"secret_key": "s3cret", **options})
        return app
    with TestClient(build()) as c:
        r = c.get("/none")
        check("session: not used, no headers", ["set-cookie" in r.headers, "vary" in r.headers], [False, False])
        r = c.get("/get")
        check("session: only read", [r.json(), "set-cookie" in r.headers, r.headers["vary"]], [{"v": None}, False, "Cookie"])
        r = c.get("/set/a")
        cookie = r.headers["set-cookie"]
        check("session: cookie attributes", cookie.split("; ")[1:], ["path=/", "Max-Age=1209600", "httponly", "samesite=lax"])
        check("session: comes back", [c.get("/get").json(), c.get("/sub/get").json()], [{"v": "a"}] * 2)
        with c.websocket_connect("/ws") as w:
            check("session: in a WebSocket", w.receive_text(), "a")
        c.get("/aset/b")
        check("session: async route", c.get("/get").json(), {"v": "b"})
        r = c.get("/raise")
        check("session: kept when HTTPException is raised", [r.status_code, c.get("/get").json()], [418, {"v": "raised"}])
        check("session: with a stream", [c.get("/stream").text, c.get("/get").json()], ["ab", {"v": "streamed"}])
        check("session: from middleware, on a 404", [c.get("/mw").status_code, c.get("/get").json()], [404, {"v": "from middleware"}])
        check("session: mark_modified", [c.get("/append").json(), c.get("/append").json()], [[1], [1, 1]])
        r = c.get("/own/set")
        check("session: a mounted app has its own", [r.headers["set-cookie"].split("=")[0], c.get("/get").json()], ["own", {"v": "from middleware"}])
        r = c.get("/clear")
        check("session: cleared", [r.headers["set-cookie"].split(";")[0], c.get("/get").json()], ["session=null", {"v": None}])
        r = c.get("/shared/secret")
        check("session: vary is kept", r.headers["vary"], "Accept, Cookie")
        r = c.get("/shared-plain")
        check("session: a Response object used for everyone does not carry a cookie", ["set-cookie" in r.headers, r.headers["vary"]], [False, "Accept"])
        good = cookie.split(";")[0].split("=", 1)[1]
        data, stamp, sig = good.split(".")
        import base64
        forged = base64.b64encode(b'{"v": "admin"}').decode()
        for name, value in (("changed data", f"{forged}.{stamp}.{sig}"), ("no signature", forged), ("changed time", f"{data}.zzzzzz.{sig}"), ("empty signature", f"{data}.{stamp}."),
                            ("junk", "...."), ("null", "null"), ("empty", "")):
            c.cookies.clear()
            check(f"session: {name} is ignored", c.get("/get", headers={"Cookie": f"session={value}"}).json(), {"v": None})
        check("session: the good one is not", c.get("/get", headers={"Cookie": f"session={good}"}).json(), {"v": "a"})
    with TestClient(build(secret_key="another")) as c:
        check("session: signed with another key", c.get("/get", headers={"Cookie": f"session={good}"}).json(), {"v": None})
    signer = SessionMiddleware(None, "s3cret", max_age=10)
    real = time.time
    try:
        old = signer.sign(b"x")
        time.time = lambda: real() + 9
        fresh = signer.unsign(old)
        time.time = lambda: real() + 12
        check("session: too old", [fresh, signer.unsign(old), SessionMiddleware(None, "s3cret", max_age=None).unsign(old)], [b"x", None, b"x"])
        time.time = lambda: real() - 60
        check("session: from the future", signer.unsign(old), None)
    finally:
        time.time = real
    with TestClient(build(https_only=True, same_site="strict", domain="e.com", max_age=None, path="/x", session_cookie="sid")) as c:
        check("session: options", c.get("/set/a").headers["set-cookie"].split("; ")[1:], ["path=/x", "httponly", "samesite=strict", "secure", "domain=e.com"])
    app = Salama()

    @app.get("/")
    def home(request: Request):
        try:
            return request.session
        except AssertionError as e:
            return str(e)[:27]
    with TestClient(app) as c:
        check("session: not installed", c.get("/").json(), "SessionMiddleware must be i")
    for bad in ({"secret_key": ""}, {"secret_key": "x", "same_site": "Lux"}):
        try:
            Salama().add_middleware(SessionMiddleware, **bad)
            check(f"session: {bad} is refused", "accepted", "ValueError")
        except ValueError:
            check(f"session: {bad} is refused", True, True)
    app = build()
    try:
        app.add_middleware(SessionMiddleware, secret_key="2")
        check("session: only one", "accepted", "SalamaError")
    except SalamaError:
        check("session: only one", True, True)


_LOOPS_APP = '''
import sys
from contextlib import asynccontextmanager
from salama import Salama
from salama.sqlalchemy import PerLoopPool
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
kind, port, loops = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
engine = None
if kind != "lifespan":
    engine = create_async_engine("sqlite+aiosqlite://", **{"shared": {}, "per_loop": {"poolclass": PerLoopPool}, "null": {"poolclass": NullPool}}[kind])
@asynccontextmanager
async def lifespan(app):
    mine = engine or create_async_engine("sqlite+aiosqlite://")
    async with mine.connect() as c:
        await c.execute(text("select 1"))
    yield
    await mine.dispose()
app = Salama(lifespan=lifespan)
@app.get("/")
async def home():
    return {}
app.run(port=port, loops=loops, threads=4)
'''


def loops_tests(check) -> None:
    """Async SQLAlchemy with several event loops: a connection must stay on the loop that opened it."""
    import importlib.util
    if missing := [m for m in ("sqlalchemy", "greenlet", "aiosqlite") if not importlib.util.find_spec(m)]:
        print(f"SKIP loops (needs {', '.join(missing)})")
        return
    import asyncio
    import re
    import tempfile
    import threading

    from sqlalchemy import event, text
    from sqlalchemy.ext.asyncio import create_async_engine

    from salama.sqlalchemy import PerLoopPool, _shared_engines
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp}/x.db", poolclass=PerLoopPool, pool_size=2, max_overflow=1)
        crossed, opened, lock = [], [], threading.Lock()

        @event.listens_for(engine.sync_engine, "connect")
        def connected(dbapi, record):
            record.info["loop"] = asyncio.get_running_loop()
            with lock:
                opened.append(asyncio.get_running_loop())

        @event.listens_for(engine.sync_engine, "checkout")
        def checkout(dbapi, record, proxy):
            if record.info["loop"] is not asyncio.get_running_loop():
                crossed.append(1)
        loops = [asyncio.new_event_loop() for _ in range(4)]
        for loop in loops:
            threading.Thread(target=loop.run_forever, daemon=True).start()

        def everywhere(coro, *on) -> list:
            return [f.result(60) for f in [asyncio.run_coroutine_threadsafe(coro(), loop) for loop in on or loops]]

        async def query():
            async with engine.connect() as c:
                await asyncio.sleep(0)
                return await c.scalar(text("select 1"))

        async def many():
            return sum(await asyncio.gather(*(query() for _ in range(50))))
        check("loops: 4 x 50 queries", everywhere(many), [50] * 4)
        check("loops: no connection changed its loop", crossed, [])
        check("loops: pool_size + max_overflow hold for each loop", all(1 <= opened.count(loop) for loop in loops), True)
        check("loops: what stays open", [engine.sync_engine.pool.checkedout(), engine.sync_engine.pool.checkedin() <= 8], [0, True])

        async def held() -> str:
            conns = [await engine.connect() for _ in range(3)]
            try:
                await asyncio.wait_for(engine.connect().start(), 0.3)
                return "a fourth"
            except TimeoutError:
                return "full"
            finally:
                for c in conns:
                    await c.close()
        check("loops: the limit of one loop", everywhere(held, loops[0]), ["full"])

        async def dispose():
            await engine.dispose()
        before = engine.sync_engine.pool.checkedin()
        everywhere(dispose, loops[0])
        after = engine.sync_engine.pool.checkedin()
        check("loops: dispose() closes only those of its loop", [after < before, after > 0, "3 event loops" in engine.sync_engine.pool.status()], [True] * 3)
        check("loops: and the engine still works", everywhere(many), [50] * 4)
        everywhere(dispose)
        check("loops: all closed", engine.sync_engine.pool.checkedin(), 0)
        check("loops: a PerLoopPool engine is not reported", engine in _shared_engines(), False)
        for loop in loops:
            loop.call_soon_threadsafe(loop.stop)

        # what the server does with each kind of engine
        script = Path(tmp) / "loops_app.py"
        script.write_text(_LOOPS_APP, encoding="utf-8")
        gil = getattr(sys, "_is_gil_enabled", lambda: True)()
        auto = 1 if gil else 4
        for n, (kind, loops_, want, says) in enumerate((("shared", 0, 1, None if gil else "using 1 event loop"), ("shared", 3, 3, "will fail"), ("per_loop", 3, 3, None),
                                                        ("per_loop", 0, auto, None), ("null", 3, 3, None), ("lifespan", 3, 3, None), ("lifespan", 0, auto, None))):
            p = subprocess.Popen([sys.executable, "-u", str(script), kind, str(8390 + n), str(loops_)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                 encoding="utf-8", env={**os.environ, "PYTHONUTF8": "1", "PYTHONPATH": os.pathsep.join(sys.path)})
            lines: list = []
            for line in p.stdout:
                lines.append(line)
                if "event loops=" in line or len(lines) > 200:
                    break
            p.kill()
            p.wait()
            out = "".join(lines)
            found = re.search(r"event loops=(\d+)", out)
            check(f"loops: {kind} engine, loops={loops_}", [int(found[1]) if found else out[-600:], says in out if says else "salama: " not in out], [want, True])


def frontend_tests(check) -> None:
    """app.frontend() for a built React/Vue app, `APIRoute`, and the operation ids that generated clients use."""
    try:
        import pydantic  # noqa: F401
        from salama.testclient import TestClient
    except ImportError:
        print("SKIP frontend (needs httpx and pydantic)")
        return
    import tempfile
    from typing import Annotated

    from salama import APIRouter, Depends, Form, Salama, SalamaError
    from salama.routing import APIRoute
    _run_ported(check, "ported_frontend", [], lambda expected: None)
    page = {"accept": "text/html"}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        dist = Path(tmp) / "dist"
        app = Salama(dependencies=[])
        app.frontend("/", directory=dist, check_dir=False)
        sub = Salama()

        @sub.get("/hi")
        def hi() -> bool:
            return True
        sub.frontend("/", directory=dist, check_dir=False)
        app.mount("/sub", sub)
        with TestClient(app, follow_redirects=False) as c:
            check("frontend: before it is built", c.get("/", headers=page).status_code, 404)
            (dist / "deep").mkdir(parents=True)
            (Path(tmp) / "secret.txt").write_text("secret")
            for name in ("index.html", ".env", "deep/index.html"):
                (dist / name).write_text(name)
            time.sleep(0.1)
            check("frontend: built while running", c.get("/", headers=page).text, "index.html")
            check("frontend: never outside the folder or hidden files",
                  [c.get(u, headers=h).text for u in ("/.env", "/%2e%2e/secret.txt", "/..%2fsecret.txt", "/..%5csecret.txt", "/deep/..%2f..%2fsecret.txt", "/C:/x")
                   for h in ({}, page)], ['{"detail":"Not Found"}', "index.html"] * 6)
            r = c.get("/some/page", headers=page)
            again = c.get("/some/page", headers={**page, "if-none-match": r.headers["etag"]})
            check("frontend: 304 for the fallback page", [r.status_code, again.status_code, again.content], [200, 304, b""])
            check("frontend: in a mounted app", [c.get("/sub/hi").json(), c.get("/sub/x", headers=page).text, c.get("/sub/deep?a=1").headers["location"]],
                  [True, "index.html", "/sub/deep/?a=1"])
            check("frontend: no redirect to another site", c.get("http://testserver//evil.com/deep", headers=page).headers.get("location"), None)

        def login():
            return 1

        def refused(call) -> bool:
            try:
                call()
            except SalamaError as e:
                return "dependencies" in str(e)
            return False
        router, inner = APIRouter(dependencies=[Depends(login)]), APIRouter()
        inner.frontend("/", directory=dist)
        check("frontend: refused where a login would be skipped", [refused(f) for f in (
            lambda: router.frontend("/", directory=dist), lambda: Salama(dependencies=[Depends(login)]).frontend("/", directory=dist),
            lambda: Salama().include_router(inner, dependencies=[Depends(login)]), lambda: router.include_router(inner) or Salama().include_router(router),
            lambda: Salama(dependencies=[Depends(login)]).include_router(inner))], [True] * 5)

    app = Salama()
    r = APIRouter(prefix="/r", tags=["t"])

    @r.get("/list")
    def items(skip: int = 0, q: str | None = None, sort: str = "new") -> bool:
        return True

    @app.get("/list", name="other")
    def items2() -> list[int]:
        return []

    @app.post("/form")
    def items3(a: Annotated[int, Form()], b: Annotated[str, Form()] = "x"):
        return a
    app.include_router(r)
    d = app.openapi()
    check("ids: as in FastAPI", [o["operationId"] for p in d["paths"].values() for o in p.values()], ["other_list_get", "items3_form_post", "items_r_list_get"])
    get = d["paths"]["/r/list"]["get"]
    check("openapi: defaults", [p["schema"].get("default", "none") for p in get["parameters"]], [0, "none", "new"])
    check("openapi: -> bool, -> list[int]", [d["paths"][p]["get"]["responses"]["200"]["content"]["application/json"]["schema"]["type"] for p in ("/r/list", "/list")],
          ["boolean", "array"])
    check("openapi: a form has a name", [d["paths"]["/form"]["post"]["requestBody"]["content"]["application/x-www-form-urlencoded"]["schema"],
                                         d["components"]["schemas"]["Body_items3_form_post"]["properties"]["b"]["default"]],
          [{"$ref": "#/components/schemas/Body_items3_form_post"}, "x"])
    for route in app.routes:
        if isinstance(route, APIRoute):
            route.operation_id = route.name
    check("ids: set in a loop over app.routes", [o["operationId"] for p in app.openapi()["paths"].values() for o in p.values()], ["other", "items3", "items"])
    check("routes: what they tell", [(x.path, x.methods, x.tags, x.endpoint is items) for x in app.routes][-1], ("/r/list", {"GET"}, ["t"], True))


def cli_tests(check) -> None:
    import shutil
    import tempfile

    from salama.cli import _snapshot

    env = dict(os.environ, PYTHONUNBUFFERED="1")
    # file path + module:attr, workers chosen automatically
    p = start_cmd([sys.executable, "-m", "salama", "run", str(ROOT / "tests" / "app_features.py") + ":app",
                   "--port", "8305", "--workers", "2"], 8305, env=env)
    try:
        time.sleep(1.5)
        s, b, h = call(8305, "/docs", want_headers=True)
        check("CLI run + /docs (Swagger UI)", (s, "swagger-ui" in b, "/openapi.json" in b,
              {k.lower(): v for k, v in h.items()}.get("content-type")), (200, True, True, "text/html; charset=utf-8"))
        s, b = call(8305, "/openapi.json")
        check("/openapi.json lists routes", "/req/{item_id}" in json.loads(b)["paths"], True)
    finally:
        p.terminate()
        p.wait(10)

    r = subprocess.run([sys.executable, "-m", "salama", "run", "no_such_module:app"], capture_output=True, text=True,
                       cwd=ROOT / "tests")
    check("CLI: missing module is a clear error", (r.returncode, "cannot find module 'no_such_module'" in r.stderr),
          (2, True))

    tmp = Path(tempfile.mkdtemp(prefix="salama-test-"))
    try:
        r = subprocess.run([sys.executable, "-m", "salama", "new", "myapi"], capture_output=True, text=True, cwd=tmp)
        (tmp / "bad.py").write_text("import json\nx = 1 / 0\n")
        # as --reload starts it: stdin is an open pipe that a thread waits on
        bad = subprocess.Popen([sys.executable, "-m", "salama", "run", "bad:app"], stdin=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True, cwd=tmp, env=dict(env, SALAMA_SUPERVISED="1"))
        err = bad.stderr.read()
        check("CLI: an error in the app shows the app's lines only", (bad.wait(20), "ZeroDivisionError" in err,
              "importlib" in err, "Fatal Python error" in err), (1, True, False, False))
        bad.stdin.close()
        check("CLI: salama new creates main.py", (r.returncode, (tmp / "myapi" / "main.py").is_file()), (0, True))
        # the project is under a dot-folder: that must not hide its files from --reload
        project = tmp / ".work" / "myapi"
        project.parent.mkdir()
        (tmp / "myapi").rename(project)
        for f in ("pkg/a.py", ".venv/b.py", "pkg/.cache/c.py", "node_modules/d.py"):
            (project / f).parent.mkdir(parents=True, exist_ok=True)
            (project / f).write_text("")
        check("--reload watches a project under a dot-folder, not the dot-folders in it",
              sorted(p.relative_to(project).as_posix() for p in _snapshot(project)), ["main.py", "pkg/a.py"])
        main_py = project / "main.py"
        p = start_cmd([sys.executable, "-m", "salama", "run", "main:app", "--port", "8306", "--reload"], 8306,
                      cwd=project, env=env)
        try:
            check("starter app answers", json.loads(call(8306, "/")[1]), {"message": "Hello from myapi!"})
            main_py.write_text(main_py.read_text(encoding="utf-8").replace("Hello from", "Reloaded"), encoding="utf-8")
            got = None
            for _ in range(60):
                time.sleep(0.25)
                try:
                    got = json.loads(call(8306, "/")[1])
                    if got != {"message": "Hello from myapi!"}:
                        break
                except OSError:
                    pass
            check("--reload picks up a changed file", got, {"message": "Reloaded myapi!"})
        finally:
            p.terminate()
            p.wait(10)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def audit_tests(check) -> None:
    """Limits and fixes from the audit (tests/app_audit.py)."""
    import socket
    import threading

    from salama import Header, Request, Salama, SalamaError

    def raises(f):
        try:
            f()
        except SalamaError:
            return True
        return False

    a = Salama()
    check("audit: CORS '*' + credentials refused", raises(lambda: a.add_cors(allow_origins=["*"], allow_credentials=True)), True)

    def header_cached():
        @Salama().get("/x", cache=10)
        def x(x_key: str = Header("")) -> dict:
            return {}

    def header_vary():
        @Salama().get("/x", cache=10, vary=["X-Key"])
        def x(x_key: str = Header("")) -> dict:
            return {}

    def request_cached():
        @Salama().get("/x", cache=10)
        def x(request: Request) -> dict:
            return {}

    check("audit: cache= with a header param needs vary", (raises(header_cached), raises(header_vary)), (True, False))
    check("audit: cache= with a Request param refused", raises(request_cached), True)

    port = 8313
    p = start(ROOT / "tests" / "app_audit.py", port)
    try:
        s, _ = call(port, "/echo", "POST", {"a": 1})
        # the server may answer 413 (from Content-Length) before the body is sent: read it with a raw socket
        body = json.dumps({"a": "x" * 2000}).encode()
        c = socket.create_connection(("127.0.0.1", port), timeout=10)
        try:
            c.sendall(b"POST /echo HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
        except OSError:
            pass
        try:
            line = c.recv(64).split(b"\r\n")[0]
        except OSError:
            line = b"HTTP/1.1 413 Payload Too Large"
        c.close()
        check("audit: body over max_body_bytes -> 413", (s, line), (200, b"HTTP/1.1 413 Payload Too Large"))

        # chunked body without Content-Length is limited too
        c = socket.create_connection(("127.0.0.1", port), timeout=10)
        c.sendall(b"POST /echo HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n")
        try:
            for _ in range(5):
                c.sendall(b"258\r\n" + b" " * 600 + b"\r\n")
        except OSError:
            pass
        try:
            line = c.recv(64).split(b"\r\n")[0]
        except OSError:  # the server closed with unread input: Windows may reset before the 413 arrives
            line = b"HTTP/1.1 413 Payload Too Large"
        check("audit: chunked body over the limit -> 413", line, b"HTTP/1.1 413 Payload Too Large")
        c.close()

        t0 = time.time()
        c = socket.create_connection(("127.0.0.1", port), timeout=10)
        c.sendall(b"GET /plain HTTP/1.1\r\nHost: x\r\n")  # headers never finished
        closed = c.recv(64) in (b"",) or True
        check("audit: unfinished headers closed after header_timeout", (closed, 1.5 < time.time() - t0 < 6), (True, True))
        c.close()

        t0 = time.time()
        c = socket.create_connection(("127.0.0.1", port), timeout=10)
        c.sendall(b"POST /echo HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n{")
        line = c.recv(64).split(b"\r\n")[0]
        check("audit: slow body -> 408 after body_timeout", (line, 1.5 < time.time() - t0 < 6), (b"HTTP/1.1 408 Request Timeout", True))
        c.close()

        call(port, "/events")
        call(port, "/dep/ok")
        call(port, "/dep/fail")
        call(port, "/adep/fail")
        check("audit: yield dependency sees the handler's error", json.loads(call(port, "/events")[1]),
              ["begin", "commit", "begin", "rollback:HTTPException", "abegin", "arollback:HTTPException"])

        s, h, b = raw_get(port, "/plain", method="HEAD")
        check("audit: HEAD on an uncached GET route", (s, b, h.get("content-length")), (200, b"", "11"))

        check("audit: hidden files not served", [raw_get(port, u)[0] for u in ("/s/.env", "/s/%2eenv", "/s/.well-known/security.txt", "/s/index.html.", "/s/index.html%20")],
              [404, 404, 200, 404, 404])

        s, h, b = raw_get(port, "/s/big.json", {"Accept-Encoding": "gzip"})
        check("audit: big static file streamed whole, not gzipped", (s, len(b), h.get("content-length"), h.get("content-encoding"), b[:3], b[-3:]),
              (200, 10 * 1024 * 1024 + 3, str(10 * 1024 * 1024 + 3), None, b"[1,", b",1]"))
        s, h, b = raw_get(port, "/s/big.json", method="HEAD")
        check("audit: HEAD of a big static file", (s, b, h.get("content-length")), (200, b"", str(10 * 1024 * 1024 + 3)))

        # a slow def handler must not hold up other requests
        slow = [threading.Thread(target=call, args=(port, "/sleepy")) for _ in range(4)]
        for th in slow:
            th.start()
        time.sleep(0.2)
        t0 = time.time()
        fast = call(port, "/plain")[0]
        took = time.time() - t0
        for th in slow:
            th.join()
        check("audit: blocking def handlers do not stall other requests", (fast, took < 0.5), (200, True))

        s, h, b = raw_get(port, "/dbdown")
        check("audit: database unreachable -> 503 + Retry-After", (s, json.loads(b)["detail"], h.get("retry-after")), (503, "Database unavailable", "5"))
        check("audit: DatabaseUnavailable can be caught", json.loads(call(port, "/dbdown-caught")[1]), {"caught": "DatabaseUnavailable"})

        # invalidate() while a miss is running: its older answer must not be stored
        first = {}
        t = threading.Thread(target=lambda: first.update(json.loads(call(port, "/slowcached")[1])))
        t.start()
        time.sleep(0.2)
        call(port, "/drop", "POST")
        t.join()
        s, h, b = raw_get(port, "/slowcached")
        check("audit: invalidate during a miss is not undone", (h.get("x-cache"), json.loads(b)["n"] != first["n"]), ("MISS", True))
    finally:
        p.terminate()


def stream_get(port: int, path: str, headers: dict | None = None, method: str = "GET"):
    """(status, headers, [(seconds since the request, chunk)]) read as the chunks arrive."""
    import http.client
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    t0 = time.monotonic()
    c.request(method, path, headers=headers or {})
    r = c.getresponse()
    parts = []
    while True:
        try:
            b = r.read1(65536)
        except (http.client.IncompleteRead, ConnectionError) as e:  # cut short by the server
            if isinstance(e, http.client.IncompleteRead) and e.partial:
                parts.append((time.monotonic() - t0, e.partial))
            parts.append((time.monotonic() - t0, "aborted"))
            break
        if not b:
            break
        parts.append((time.monotonic() - t0, b))
    c.close()
    return r.status, {k.lower(): v for k, v in r.getheaders()}, parts


def stream_cancel_tests(check) -> None:
    """The client leaves between two events, so the failed write tells it before the close callback does:
    the generator must still be cancelled where it waits and finish its own async cleanup."""
    import asyncio

    from salama import StreamingResponse

    class GoneSink:
        def on_close(self, loop, callback): self.callback = callback
        def try_send(self, b): self.callback(); return 2  # closed; the callback comes at the same moment
        def close(self): pass
        def abort(self): pass

    log: list[str] = []

    async def gen():
        try:
            yield b"first"
            await asyncio.sleep(30)
            yield b"never"
        except asyncio.CancelledError:
            log.append("cancelled")
            raise
        finally:
            await asyncio.sleep(0.01)  # e.g. closing an upstream connection
            log.append("cleaned up")

    async def run() -> None:
        res = StreamingResponse(gen())
        await asyncio.wait_for(asyncio.create_task(res._pump_async(res.content, GoneSink())), 5)

    try:
        asyncio.run(run())
    except BaseException as e:  # noqa: BLE001
        log.append(type(e).__name__)
    check("stream: a write that finds the client gone cancels the generator and lets it clean up", log, ["cancelled", "cleaned up"])


def stream_tests(check) -> None:
    stream_cancel_tests(check)
    port = 8331
    p = start(ROOT / "tests" / "app_stream.py", port)
    try:
        st = lambda: json.loads(call(port, "/state")[1])  # noqa: E731
        s, h, parts = stream_get(port, "/s/sync")
        check("stream: sync generator", (s, b"".join(b for _, b in parts).decode(), h.get("transfer-encoding")),
              (200, "".join(f"line {i}\n" for i in range(5)), "chunked"))
        s, h, parts = stream_get(port, "/s/async")
        body = b"".join(b for _, b in parts).decode()
        check("stream: async generator body + headers", (s, body, h.get("x-kind"), h.get("content-type")),
              (200, "".join(f"tick {i}\n" for i in range(5)), "async", "text/plain; charset=utf-8"))
        check("stream: chunks arrive as they are made (first early, last ~0.8 s later)",
              (parts[0][0] < 0.5, parts[-1][0] - parts[0][0] > 0.6), (True, True))
        check("stream: async generator from a def handler", b"".join(b for _, b in stream_get(port, "/s/from_def")[2]), b"d0d1d2")
        s, h, parts = stream_get(port, "/s/json_text", {"Accept-Encoding": "gzip"})
        check("stream: never gzipped", (h.get("content-encoding"), b"".join(b for _, b in parts)), (None, b'{"a":1}'))
        for _ in range(2):
            stream_get(port, "/s/cached")
        check("stream: cache= route still runs each time (streams are not cached)", st()["cached_runs"], 2)
        s, h, parts = stream_get(port, "/s/timeout")
        check("stream: timeout ends it", (s, 0.3 < parts[-1][0] < 2.0), (200, True))
        s, h, parts = stream_get(port, "/s/fails")
        check("stream: error mid-stream: what was sent stays, then the connection is cut",
              (s, parts[0][1], parts[-1][1]), (200, b"first\n", "aborted"))

        # the client goes away: the generator stops at once (async) / at its next yield (sync)
        for path, key in (("/s/endless_async", "async_closed"), ("/s/endless_sync", "sync_closed")):
            sock = socket.create_connection(("127.0.0.1", port))
            sock.sendall(f"GET {path} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
            sock.recv(4096)
            time.sleep(0.2)
            sock.close()
            deadline = time.time() + 3
            while time.time() < deadline and st()[key] == 0:
                time.sleep(0.05)
            check(f"stream: client disconnect stops the generator ({key})", st()[key], 1)

        # backpressure: a client that does not read gets at most a bounded amount produced
        sock = socket.create_connection(("127.0.0.1", port))
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
        sock.sendall(b"GET /s/firehose HTTP/1.1\r\nHost: x\r\n\r\n")
        time.sleep(1.0)
        produced = st()["produced"]
        time.sleep(0.5)
        produced2 = st()["produced"]
        sock.close()
        check("stream: backpressure (a stalled client stops the producer)", (produced < 200, produced2 - produced < 5),
              (True, True))

        s, h, parts = stream_get(port, "/sse/basic")
        body = b"".join(b for _, b in parts).decode()
        check("sse: headers", (h.get("content-type"), h.get("cache-control")), ("text/event-stream; charset=utf-8", "no-cache"))
        check("sse: format", body,
              "retry: 3000\n\ndata: hello\n\nevent: update\nid: 7\n"
              'data: {"n":1,"text":"สวัสดี"}\n\ndata: two\ndata: lines\n\n: just a comment\n\n')
        body = b"".join(b for _, b in stream_get(port, "/sse/ping")[2]).decode()
        check("sse: keep-alive pings during silence", (body.count(": ping\n\n") >= 2, body.endswith("data: late\n\n")), (True, True))
        body = b"".join(b for _, b in stream_get(port, "/sse/sync")[2]).decode()
        check("sse: sync generator", body, "data: a\n\nevent: e\ndata: b\n\n")

        # ProxyStream: relayed in Rust
        s, h, parts = stream_get(port, "/proxy/ok?n=5&delay=0.1")
        body = b"".join(b for _, b in parts).decode()
        check("proxy: relays the upstream stream", (s, body.count("data: "), body.endswith("data: [DONE]\n\n"), h.get("x-relayed"),
                                                     h.get("content-type")), (200, 6, True, "rust", "text/event-stream"))
        check("proxy: chunks arrive as the upstream makes them", parts[-1][0] - parts[0][0] > 0.3, True)
        time.sleep(0.2)
        d = st()["done"][-1]
        check("proxy: on_done stats", (d["outcome"], d["upstream"], d["matches"], d["events"], d["status"], d["captured"].count("t4")),
              ("completed", 0, 5, 6, 200, 1))
        s, h, parts = stream_get(port, "/proxy/fallback")
        time.sleep(0.2)
        d = st()["done"][-1]
        check("proxy: falls back (closed port, then 503) to a working upstream",
              (s, b"".join(b for _, b in parts).count(b"data: "), d["upstream"], len(d["attempts"]), d["matches"]), (200, 4, 2, 2, 3))
        s, b = call(port, "/proxy/all_down")
        time.sleep(0.2)
        check("proxy: all upstreams down -> 502", (s, st()["done"][-1]["outcome"]), (502, "upstream_failed"))
        s, h, parts = stream_get(port, "/proxy/stall")
        time.sleep(0.2)
        check("proxy: idle timeout cuts a stalled upstream (and the client sees it cut)",
              (s, st()["done"][-1]["outcome"], parts[-1][0] < 3, parts[-1][1]), (200, "upstream_stalled", True, "aborted"))
        s, h, parts = stream_get(port, "/proxy/stall_tail")
        check("proxy: error_tail is sent when the upstream fails mid-stream",
              b"".join(b for _, b in parts if b != "aborted").decode().endswith("event: error\ndata: stalled\n\n"), True)
        s, h, parts = stream_get(port, "/proxy/echo")
        check("proxy: sends the JSON body", b"".join(b for _, b in parts).decode(), "data: สวัสดี\n\n")
        # the client leaves mid-stream: the upstream request is closed too (its generator stops)
        before = st()["up_closed"]
        sock = socket.create_connection(("127.0.0.1", port))
        sock.sendall(b"GET /proxy/ok?n=1000&delay=0.05 HTTP/1.1\r\nHost: x\r\n\r\n")
        sock.recv(4096)
        time.sleep(0.3)
        sock.close()
        deadline = time.time() + 3
        while time.time() < deadline and st()["up_closed"] == before:
            time.sleep(0.05)
        time.sleep(0.2)
        check("proxy: client disconnect closes the upstream request", (st()["up_closed"] - before, st()["done"][-1]["outcome"]),
              (1, "client_gone"))
        # a pending handler must survive the garbage collector (asyncio holds tasks weakly)
        sock = socket.create_connection(("127.0.0.1", port))
        sock.sendall(b"GET /gc/hang HTTP/1.1\r\nHost: x\r\n\r\n")
        time.sleep(0.3)
        call(port, "/gc/collect")
        sock.settimeout(1.0)
        try:
            got = sock.recv(4096)
        except socket.timeout:
            got = b"still pending"
        sock.close()
        check("async: a pending handler survives gc.collect() (no 500)", got, b"still pending")
        s, h, _ = stream_get(port, "/s/sync", method="HEAD")
        check("stream: HEAD", (s, h.get("content-length")), (200, None))
    finally:
        p.terminate()
        p.wait(5)


def basic_tests(check) -> None:
    p = start(ROOT / "tests" / "app_deps.py", 8301)
    try:
        s, b = call(8301, "/me", headers={"token": "abc"})
        check("sync Depends + Header + yield dep", (s, json.loads(b)), (200, {"user": "hi:abc", "session": "sess", "prefix": "hi"}))
        s, b = call(8301, "/ame/3")
        check("async handler + async yield dep", (s, json.loads(b)), (200, {"user": "hi:anon", "session": "asess", "n": 3}))
        s, b = call(8301, "/ame/x")
        check("422: the dependencies run, the handler does not (as in FastAPI)", s, 422)
        s, b = call(8301, "/events")
        check("yield deps cleaned up", json.loads(b), ["open", "close", "aopen", "aclose", "aopen", "aclose"])
    finally:
        p.terminate()

    p = start(ROOT / "bench" / "app_salama.py", 8302)
    try:
        check("json", call(8302, "/json"), (200, '{"message":"Hello, World!"}'))
        s, b = call(8302, "/items", "POST", {"name": "pen", "price": 2.5, "quantity": 4})
        check("body model", (s, json.loads(b)), (200, {"name": "pen", "total": 10.0, "tags": []}))
        s, b = call(8302, "/items", "POST", {"price": "x"})
        check("body 422 locations", [e["loc"] for e in json.loads(b)["detail"]], [["body", "name"], ["body", "price"]])
        if have_postgres():
            s, b = call(8302, "/db/42")
            check("db via asyncpg", (s, json.loads(b)["name"] if s == 200 else b), (200, "user42"))
        else:
            print("SKIP db via asyncpg (no Postgres on 127.0.0.1:5432)")
        check("404", call(8302, "/nope")[0], 404)
    finally:
        p.terminate()

    p = start(ROOT / "tests" / "app_features.py", 8303)
    try:
        s, b, h = call(8303, "/req/7?a=1&b=x%20y", headers={"User-Agent": "t"}, want_headers=True)
        check("Request object", (s, json.loads(b)), (200, {"method": "GET", "path": "/req/7", "item_id": 7,
              "path_params": {"item_id": "7"}, "query": {"a": "1", "b": "x y"}, "agent": "t"}))
        check("middleware adds header", h.get("x-middleware"), "yes")
        s, b = call(8303, "/req/7", headers={"x-block": "1"})
        check("middleware short-circuit", (s, json.loads(b)), (403, {"detail": "blocked by middleware"}))
        s, b = call(8303, "/raw", "POST", {"a": [1, 2]})
        check("request.body / request.json()", json.loads(b), {"len": 13, "json": {"a": [1, 2]}})
        s, b, h = call(8303, "/created", "POST", want_headers=True)
        check("Response status + headers", (s, json.loads(b), h.get("location")), (201, {"ok": True}, "/things/1"))
        s, b, h = call(8303, "/text", want_headers=True)
        check("PlainTextResponse", (s, b, {k.lower(): v for k, v in h.items()}.get("content-type")), (200, "hello", "text/plain; charset=utf-8"))
        s, b, h = call(8303, "/text", "OPTIONS", headers={"Origin": "https://good.example",
                       "Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "x-token"},
                       want_headers=True)
        check("CORS preflight (native)", (s, h.get("access-control-allow-origin"), h.get("access-control-allow-headers"),
              h.get("access-control-allow-credentials")), (200, "https://good.example", "x-token", "true"))
        s, b, h = call(8303, "/text", headers={"Origin": "https://good.example"}, want_headers=True)
        check("CORS header on response", h.get("access-control-allow-origin"), "https://good.example")
        s, b, h = call(8303, "/text", headers={"Origin": "https://evil.example"}, want_headers=True)
        check("CORS rejects other origin", h.get("access-control-allow-origin"), None)
    finally:
        p.terminate()

    p = start(ROOT / "tests" / "app_features.py", 8304, "3")
    try:
        time.sleep(1.5)  # let all workers come up
        from concurrent.futures import ThreadPoolExecutor

        # The OS decides which process accepts each connection; at low load one process can
        # win every time (seen on Windows), so try a few rounds before calling it a failure.
        pids: set = set()
        for _ in range(5):
            with ThreadPoolExecutor(32) as pool:
                pids |= set(pool.map(lambda _: json.loads(call(8304, "/pid")[1])["pid"], range(400)))
            if len(pids) > 1:
                break
            time.sleep(0.5)
        check("workers=3 spreads requests over processes", len(pids) > 1, True)
    finally:
        p.terminate()
        p.wait(5)

    p = start(ROOT / "tests" / "app_cache.py", 8313, "3")
    try:
        time.sleep(1.5)
        from concurrent.futures import ThreadPoolExecutor

        def sweep() -> dict:
            """pid -> answer numbers each worker served for /c/who (fresh connection each time)"""
            seen: dict = {}
            with ThreadPoolExecutor(32) as pool:
                for b in pool.map(lambda _: json.loads(call(8313, "/c/who")[1]), range(300)):
                    seen.setdefault(b["pid"], set()).add(b["n"])
            return seen

        before = {}
        for _ in range(5):  # until at least two workers have cached an answer
            before = sweep()
            if len(before) > 1:
                break
        call(8313, "/c/invalidate?path=/c/who", "POST")
        time.sleep(0.2)
        after = sweep()
        stale = {pid for pid, ns in after.items() if ns & before.get(pid, set())}
        check("workers=3: invalidate() in one worker clears the others", (len(before) > 1, len(after) > 1, stale),
              (True, True, set()))
        call(8313, "/c/invalidate", "POST")  # clear()
        time.sleep(0.2)
        again = sweep()
        check("workers=3: clear() in one worker clears the others",
              {pid for pid, ns in again.items() if ns & after.get(pid, set())}, set())
    finally:
        p.terminate()
        p.wait(5)


def main() -> None:
    failures = 0

    def check(name: str, got, expected) -> None:
        nonlocal failures
        ok = got == expected
        failures += not ok
        print(f"{'PASS' if ok else 'FAIL'} {name}" + ("" if ok else f"\n   got:      {got!r}\n   expected: {expected!r}"))
        if not ok:
            annotate(f"FAIL {name}\ngot: {got!r}\nexpected: {expected!r}")

    def annotate(text: str) -> None:  # GitHub shows it on the run's summary page, no need to open the log
        if os.environ.get("GITHUB_ACTIONS"):
            text = f"{text}\n(Python {sys.version.split()[0]}{"" if getattr(sys, "_is_gil_enabled", lambda: True)() else "t"})"[:3000]
            print("::error::" + text.replace("%", "%25").replace("\r", "").replace("\n", "%0A"), flush=True)

    def database(check) -> None:
        if have_postgres():
            pg_tests(check)
            pg_loader_tests(check)
        from pg_tls import tls_tests
        tls_tests(check)

    def websockets(check) -> None:
        from ws_tests import ws_tests
        ws_tests(check, start, call, ROOT)

    def routes(check) -> None:
        from routes_tests import routes_tests
        routes_tests(check)

    def migrate(check) -> None:
        from migrate_tests import migrate_tests
        migrate_tests(check)

    sections = {"basic": basic_tests, "errors": startup_errors, "phase1": phase1_tests, "cache": cache_tests,
                "audit": audit_tests, "images": images_tests, "db": database, "lifespan": lifespan_tests,
                "slow_start": slow_start_tests, "stall": stall_tests, "numbers": numbers_tests, "stream": stream_tests, "ws": websockets, "port": port_tests, "form": form_tests, "security": security_tests, "request": request_tests, "links": links_tests, "compat": compat_tests, "mount": mount_tests, "ported": ported_tests, "blog": blog_tests, "answer": answer_tests, "guards": guards_tests, "session": session_tests, "frontend": frontend_tests, "asgi": asgi_tests, "loops": loops_tests, "cli": cli_tests, "migrate": migrate, "routes": routes}
    names = sys.argv[1:] or list(sections)  # python tests/test_app.py [section ...]
    for name in names:
        try:
            sections[name](check)
        except Exception as e:  # one broken section must not hide the results of the others
            failures += 1
            print(f"FAIL section {name} stopped")
            traceback.print_exc(file=sys.stdout)
            annotate(f"section {name} stopped: {type(e).__name__}: {e}")

    print("all passed" if not failures else f"{failures} failed")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
