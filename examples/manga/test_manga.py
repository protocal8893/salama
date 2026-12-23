"""End-to-end tests for the manga API: the same checks against app_salama.py and app_fastapi.py, then a
comparison of their public GET answers (both run the same routes.py and SQL).

    python test_manga.py                   # each server gets a temporary SQLite copy of manga.db
    MANGA_DB=postgresql://... python test_manga.py
"""
from __future__ import annotations

import gzip
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
PY = sys.executable
SOURCE_DB = os.environ.get("MANGA_DB", str(HERE / "manga.db"))
IS_PG = SOURCE_DB.startswith(("postgres://", "postgresql://"))
failures: list[str] = []
passes = 0


def check(name: str, ok: bool, detail="") -> None:
    global passes
    if ok:
        passes += 1
    else:
        failures.append(name)
        print(f"FAIL {name} {detail}")


def req(port, method, path, body=None, token=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    h = dict(headers or {})
    if token:
        h["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data, h["Content-Type"] = json.dumps(body).encode(), "application/json"
    c.request(method, path, body=data, headers=h)
    r = c.getresponse()
    raw = r.read()
    hdrs = {k.lower(): v for k, v in r.getheaders()}
    if hdrs.get("content-encoding") == "gzip":
        raw = gzip.decompress(raw)
    c.close()
    ctype = hdrs.get("content-type", "")
    return r.status, (json.loads(raw) if raw and "json" in ctype else raw), hdrs


def start(kind: str, port: int, db: str) -> subprocess.Popen:
    env = dict(os.environ, MANGA_DB=db, MANGA_REMOTE_COVERS="0", PYTHONUNBUFFERED="1")
    if kind == "salama":
        env.pop("MANGA_IMAGES", None)
        cmd = [PY, "app_salama.py", str(port)]
    else:
        cmd = [PY, "-m", "uvicorn", "app_fastapi:app", "--port", str(port), "--log-level", "warning"]
    p = subprocess.Popen(cmd, cwd=HERE, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    t = time.time()
    while time.time() - t < 30:
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            time.sleep(0.3)
            return p
        except OSError:
            time.sleep(0.2)
    p.kill()
    raise SystemExit(f"{kind} server did not start")


def suite(kind: str, port: int) -> dict:
    s, home, _ = req(port, "GET", "/api/home")
    check(f"{kind} home", s == 200 and len(home["popular"]) == 12 and len(home["updated"]) == 18)
    first = home["popular"][0]
    check(f"{kind} card fields", {"id", "title", "cover", "chapter_count", "genres"} <= set(first) and isinstance(first["genres"], list))

    s, lst, _ = req(port, "GET", "/api/manga?sort=score&per_page=5")
    scores = [m["score"] for m in lst["items"] if m["score"] is not None]
    check(f"{kind} sort by score", s == 200 and scores == sorted(scores, reverse=True) and lst["total"] >= 5)
    s, gen, _ = req(port, "GET", "/api/genres")
    g = gen[0]["name"]
    s, by_g, _ = req(port, "GET", f"/api/manga?genre={g.replace(' ', '%20')}&per_page=60")
    check(f"{kind} genre filter", s == 200 and by_g["total"] == gen[0]["count"] and all(g in m["genres"] for m in by_g["items"]))
    word = first["title"].split()[0].lower()
    s, found, _ = req(port, "GET", f"/api/manga?q={word}")
    check(f"{kind} search", s == 200 and any(m["id"] == first["id"] for m in found["items"]), word)
    check(f"{kind} bad sort 422", req(port, "GET", "/api/manga?sort=nope")[0] == 422)
    check(f"{kind} per_page limit 422", req(port, "GET", "/api/manga?per_page=1000")[0] == 422)

    mid = first["id"]
    s, m, _ = req(port, "GET", f"/api/manga/{mid}")
    check(f"{kind} detail", s == 200 and m["id"] == mid and m["first_chapter_id"] is not None)
    check(f"{kind} detail 404", req(port, "GET", "/api/manga/999999999")[0] == 404)
    check(f"{kind} id too large 422", req(port, "GET", "/api/manga/99999999999")[0] == 422)
    s, chs, _ = req(port, "GET", f"/api/manga/{mid}/chapters")
    check(f"{kind} chapters", s == 200 and len(chs) == m["chapter_count"] and chs[0]["number"] == len(chs))
    check(f"{kind} chapters 404", req(port, "GET", "/api/manga/999999999/chapters")[0] == 404)

    s, c, _ = req(port, "GET", f"/api/chapters/{m['first_chapter_id']}")
    check(f"{kind} chapter", s == 200 and c["number"] == 1 and c["prev_id"] is None and len(c["page_urls"]) == c["pages"])
    s, c2, _ = req(port, "GET", f"/api/chapters/{c['next_id']}") if c["next_id"] else (200, {"prev_id": c["id"]}, {})
    check(f"{kind} next/prev", c2["prev_id"] == c["id"])

    # page images
    url = c["page_urls"][0]
    if kind == "salama":
        s, body, h = req(port, "GET", url + "?w=768", headers={"Accept": "image/webp,*/*"})
        check(f"{kind} page webp", s == 200 and h["content-type"] == "image/webp" and len(body) < 300_000, h.get("content-type"))
        s, body, h = req(port, "GET", url + "?w=768", headers={"Accept": "*/*"})
        check(f"{kind} page jpeg fallback", s == 200 and h["content-type"] == "image/jpeg")
        etag = h.get("etag")
        check(f"{kind} page 304", req(port, "GET", url + "?w=768", headers={"Accept": "*/*", "If-None-Match": etag})[0] == 304)
        check(f"{kind} page traversal", req(port, "GET", "/pages/..%2Fqueries.py")[0] in (400, 404))
    else:
        s, body, h = req(port, "GET", url)
        check(f"{kind} page original", s == 200 and h["content-type"] == "image/jpeg" and len(body) > 100_000)

    # accounts, bookmarks, progress
    name = "t_" + uuid.uuid4().hex[:10]
    s, reg, _ = req(port, "POST", "/api/auth/register", {"username": name, "password": "password123"})
    check(f"{kind} register", s == 201 and reg["user"]["username"] == name)
    check(f"{kind} register duplicate 409", req(port, "POST", "/api/auth/register", {"username": name, "password": "password123"})[0] == 409)
    check(f"{kind} bad username 422", req(port, "POST", "/api/auth/register", {"username": "a b c", "password": "password123"})[0] == 422)
    s, log, _ = req(port, "POST", "/api/auth/login", {"username": name, "password": "password123"})
    check(f"{kind} login", s == 200 and log["access_token"])
    check(f"{kind} wrong password 401", req(port, "POST", "/api/auth/login", {"username": name, "password": "nopenope1"})[0] == 401)
    tok = log["access_token"]
    check(f"{kind} me needs login", req(port, "GET", "/api/me/bookmarks")[0] == 401)
    check(f"{kind} forged token 401", req(port, "GET", "/api/me/bookmarks", token=tok[:-3] + "abc")[0] == 401)
    check(f"{kind} bookmark", req(port, "PUT", f"/api/me/bookmarks/{mid}", token=tok)[1] == {"bookmarked": True})
    check(f"{kind} bookmark twice", req(port, "PUT", f"/api/me/bookmarks/{mid}", token=tok)[0] == 200)
    check(f"{kind} bookmark 404", req(port, "PUT", "/api/me/bookmarks/999999999", token=tok)[0] == 404)
    s, marks, _ = req(port, "GET", "/api/me/bookmarks", token=tok)
    check(f"{kind} bookmarks list", s == 200 and [b["id"] for b in marks] == [mid])
    check(f"{kind} progress", req(port, "POST", "/api/me/progress", {"chapter_id": c["id"], "page": 999}, token=tok)[0] == 422)
    check(f"{kind} progress save", req(port, "POST", "/api/me/progress", {"chapter_id": c["id"], "page": 3}, token=tok)[1] == {"saved": True})
    check(f"{kind} progress 404", req(port, "POST", "/api/me/progress", {"chapter_id": 999999999, "page": 1}, token=tok)[0] == 404)
    s, st, _ = req(port, "GET", f"/api/me/manga/{mid}", token=tok)
    check(f"{kind} my state", st == {"bookmarked": True, "progress": {"chapter_id": c["id"], "page": 3, "number": 1}}, st)
    s, hist, _ = req(port, "GET", "/api/me/history", token=tok)
    check(f"{kind} history", s == 200 and hist[0]["id"] == mid and hist[0]["page"] == 3)
    check(f"{kind} unbookmark", req(port, "DELETE", f"/api/me/bookmarks/{mid}", token=tok)[1] == {"bookmarked": False})
    check(f"{kind} index page", req(port, "GET", "/")[0] == 200)
    return {"home": home, "list": lst, "detail": m, "chapters": chs}


def strip_urls(x):
    """Image URLs differ on purpose (pipeline vs original files); everything else must match."""
    if isinstance(x, dict):
        return {k: strip_urls(v) for k, v in x.items() if k not in ("cover", "banner", "page_urls")}
    if isinstance(x, list):
        return [strip_urls(v) for v in x]
    return x


def main() -> None:
    tmp = Path(tempfile.mkdtemp())
    procs, results = [], {}
    try:
        for kind, port in (("salama", 8190), ("fastapi", 8191)):
            db = SOURCE_DB
            if not IS_PG:
                db = str(tmp / f"{kind}.db")
                shutil.copy(SOURCE_DB, db)
            procs.append(start(kind, port, db))
            results[kind] = suite(kind, port)
        for k in results["salama"]:
            check(f"same answer: {k}", strip_urls(results["salama"][k]) == strip_urls(results["fastapi"][k]))
    finally:
        for p in procs:
            p.terminate()
            p.wait(10)
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"{passes} passed, {len(failures)} failed" + (f": {failures}" if failures else ""))
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
