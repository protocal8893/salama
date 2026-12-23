"""End-to-end tests for the anime API: the same checks against app_salama.py and app_fastapi.py,
then a comparison of their GET responses (both run the same routes.py and SQL).

    python test_anime.py                  # SQLite copy of anime.db (run load_db.py first)
    ANIME_DB=postgresql://... python test_anime.py   # a Postgres database loaded with load_db.py

With SQLite each server gets its own temporary copy of anime.db, so the tests never change it.
With Postgres the tests add a few rows (users test_*, their reviews/comments/progress).
"""
from __future__ import annotations

import gzip
import http.client
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PY = sys.executable
SOURCE_DB = os.environ.get("ANIME_DB", str(HERE / "anime.db"))
IS_PG = SOURCE_DB.startswith(("postgres://", "postgresql://"))
failures: list[str] = []
passes = 0


def check(name: str, got, want) -> None:
    global passes
    if got == want:
        passes += 1
        print(f"PASS {name}")
    else:
        failures.append(name)
        print(f"FAIL {name}\n   got:      {got!r}\n   expected: {want!r}")


def req(port: int, method: str, path: str, body=None, token: str | None = None, headers: dict | None = None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    h = dict(headers or {})
    if token:
        h["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    try:
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        raw = r.read()
        hdrs = {k.lower(): v for k, v in r.getheaders()}
        if hdrs.get("content-encoding") == "gzip":
            raw = gzip.decompress(raw)
        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            parsed = raw
        return r.status, parsed, hdrs
    finally:
        c.close()


def start(kind: str, port: int, db_url: str) -> subprocess.Popen:
    env = dict(os.environ, ANIME_DB=db_url, PYTHONUNBUFFERED="1")
    if kind == "salama":
        cmd = [PY, str(HERE / "app_salama.py"), str(port)]
    else:
        cmd = [PY, "-m", "uvicorn", "app_fastapi:app", "--port", str(port), "--log-level", "warning", "--app-dir", str(HERE)]
    p = subprocess.Popen(cmd, cwd=HERE, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    for _ in range(120):
        try:
            if req(port, "GET", "/api/health")[0] == 200:
                return p
        except OSError:
            pass
        if p.poll() is not None:
            raise RuntimeError(f"{kind} server exited: {p.stderr.read().decode(errors='replace')[-2000:]}")
        time.sleep(0.25)
    p.kill()
    raise RuntimeError(f"{kind} server did not start on port {port}")


def stop(p: subprocess.Popen) -> None:
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
    else:
        p.terminate()
    try:
        p.wait(10)
    except subprocess.TimeoutExpired:
        p.kill()


def functional(label: str, port: int) -> None:
    t = f"[{label}]"
    tag = f"{label}{random.randrange(10**6)}"

    s, b, h = req(port, "GET", "/")
    check(f"{t} static index.html", (s, b"Hanabi" in b, h.get("content-type", "").startswith("text/html")), (200, True, True))
    s, b, h = req(port, "GET", "/api/home", headers={"Accept-Encoding": "gzip"})
    check(f"{t} home: sections + gzip", (s, sorted(b), h.get("content-encoding")),
          (200, ["hero", "latest_episodes", "popular", "today", "top_rated", "trending"], "gzip"))
    check(f"{t} home: 12 popular, genres as list", (len(b["popular"]), isinstance(b["popular"][0]["genres"], list)), (12, True))

    s, b, _ = req(port, "GET", "/api/anime?q=titan&per_page=5")
    check(f"{t} search by title", (s, all("titan" in (a["title"] + " " + (a["title_english"] or "")).lower() for a in b["items"]),
                                   b["total"] >= 3), (200, True, True))
    s, b, _ = req(port, "GET", "/api/anime?genre=Action&genre=Comedy&sort=score&per_page=50")
    check(f"{t} genre filter = all genres", all({"Action", "Comedy"} <= set(a["genres"]) for a in b["items"]) and b["total"] > 0, True)
    scores = [a["score"] for a in b["items"] if a["score"] is not None]
    check(f"{t} sort=score descending", scores == sorted(scores, reverse=True), True)
    s, b, _ = req(port, "GET", "/api/anime?q=%25_%25&per_page=5")
    check(f"{t} LIKE wildcards are escaped", (s, b["total"]), (200, 0))
    s, b, _ = req(port, "GET", "/api/anime?per_page=101")
    check(f"{t} per_page le=100 -> 422", (s, b["detail"][0]["loc"]), (422, ["query", "per_page"]))
    s, b, _ = req(port, "GET", "/api/anime?status=AIRING")
    check(f"{t} status Literal -> 422", s, 422)

    s, a, _ = req(port, "GET", "/api/anime/16498")
    check(f"{t} anime detail", (s, a["title_english"], a["episode_count"] > 0, "search_text" in a, "genres_text" in a),
          (200, "Attack on Titan", True, False, False))
    check(f"{t} unknown anime -> 404", req(port, "GET", "/api/anime/999999999")[:2], (404, {"detail": "Anime not found"}))
    check(f"{t} unknown anime episodes -> 404", req(port, "GET", "/api/anime/999999999/episodes")[0], 404)
    s, eps, _ = req(port, "GET", "/api/anime/16498/episodes")
    check(f"{t} episodes in order", [e["number"] for e in eps], list(range(1, len(eps) + 1)))
    s, ep, _ = req(port, "GET", f"/api/episodes/{eps[1]['id']}")
    check(f"{t} episode prev/next", (s, ep["prev_episode_id"], ep["next_episode_id"], len(ep["youtube_id"])),
          (200, eps[0]["id"], eps[2]["id"], 11))
    check(f"{t} related excludes itself", all(r["id"] != 16498 for r in req(port, "GET", "/api/anime/16498/related")[1]), True)
    s, days, _ = req(port, "GET", "/api/schedule")
    check(f"{t} schedule has 7 days", (s, len(days), sum(len(d["anime"]) for d in days) > 0), (200, 7, True))

    # accounts
    user = {"username": f"test_{tag}", "password": "secret-pass-1", "display_name": "ทดสอบ"}
    s, b, _ = req(port, "POST", "/api/auth/register", user)
    check(f"{t} register", (s, b["user"]["username"], b["token_type"]), (201, user["username"], "bearer"))
    check(f"{t} register again -> 409", req(port, "POST", "/api/auth/register", user)[0], 409)
    check(f"{t} short password -> 422", req(port, "POST", "/api/auth/register", {"username": "abcd", "password": "x"})[0], 422)
    check(f"{t} bad username -> 422", req(port, "POST", "/api/auth/register", {"username": "a b<c>", "password": "12345678"})[0], 422)
    check(f"{t} wrong password -> 401", req(port, "POST", "/api/auth/login", {**user, "password": "nope"})[0], 401)
    s, b, _ = req(port, "POST", "/api/auth/login", {"username": user["username"], "password": user["password"]})
    token = b["access_token"]
    check(f"{t} login", (s, bool(token)), (200, True))
    s, b, _ = req(port, "POST", "/api/auth/login", {"username": "malee_senpai001", "password": "demo1234"})
    other = b["access_token"]
    check(f"{t} seeded user login (demo1234)", s, 200)
    event_http_tests(t, port, token)
    s, b, _ = req(port, "POST", "/api/auth/login", {"username": "malee_senpai001", "password": "demo1234"})
    check(f"{t} seeded user login again (hash upgraded to scrypt)", (s, bool(b.get("access_token"))), (200, True))
    ghost = {"username": f"ghost_{tag}", "password": "wrong"}
    codes = [req(port, "POST", "/api/auth/login", ghost)[0] for _ in range(6)]
    check(f"{t} 5 failed logins, then 429", codes, [401] * 5 + [429])
    check(f"{t} /me without token -> 401", req(port, "GET", "/api/me")[0], 401)
    check(f"{t} /me with forged token -> 401", req(port, "GET", "/api/me", token=token[:-3] + "abc")[0], 401)
    s, me, _ = req(port, "GET", "/api/me", token=token)
    check(f"{t} /me", (s, me["username"], me["watchlist_count"]), (200, user["username"], 0))

    # reviews
    s, b, _ = req(port, "POST", "/api/anime/16498/reviews", {"rating": 9, "text": "สนุกมาก"}, token)
    check(f"{t} post review", (s, b["rating"], b["username"]), (201, 9, user["username"]))
    s, b, _ = req(port, "POST", "/api/anime/16498/reviews", {"rating": 11, "text": "x"}, token)
    check(f"{t} rating le=10 -> 422", (s, b["detail"][0]["loc"]), (422, ["body", "rating"]))
    check(f"{t} review without login -> 401", req(port, "POST", "/api/anime/16498/reviews", {"rating": 5, "text": "x"})[0], 401)
    check(f"{t} review unknown anime -> 404",
          req(port, "POST", "/api/anime/999999999/reviews", {"rating": 5, "text": "x"}, token)[0], 404)
    s, b, _ = req(port, "GET", "/api/anime/16498/reviews?per_page=1")
    check(f"{t} newest review first", b["items"][0]["text"], "สนุกมาก")
    s, b2, _ = req(port, "POST", "/api/anime/16498/reviews", {"rating": 7, "text": "ดูรอบสองแล้วเฉย ๆ"}, token)
    s, b, _ = req(port, "GET", "/api/anime/16498/reviews?per_page=50")
    mine = [r for r in b["items"] if r["username"] == user["username"]]
    check(f"{t} second review replaces the first", (s, len(mine), mine[0]["rating"], b2["id"] == mine[0]["id"]), (200, 1, 7, True))

    # comments
    epid = eps[0]["id"]
    s, c1, _ = req(port, "POST", f"/api/episodes/{epid}/comments", {"text": "first!"}, token)
    check(f"{t} post comment", (s, c1["text"]), (201, "first!"))
    s, c2, _ = req(port, "POST", f"/api/episodes/{epid}/comments", {"text": "reply", "parent_id": c1["id"]}, other)
    check(f"{t} reply to comment", (s, c2["parent_id"]), (201, c1["id"]))
    check(f"{t} reply to comment of another episode -> 422",
          req(port, "POST", f"/api/episodes/{eps[1]['id']}/comments", {"text": "x", "parent_id": c1["id"]}, token)[0], 422)
    check(f"{t} empty comment -> 422", req(port, "POST", f"/api/episodes/{epid}/comments", {"text": ""}, token)[0], 422)
    check(f"{t} delete someone else's comment -> 403", req(port, "DELETE", f"/api/comments/{c2['id']}", token=token)[0], 403)
    check(f"{t} delete own comment", req(port, "DELETE", f"/api/comments/{c2['id']}", token=other)[:2],
          (200, {"deleted": c2["id"]}))
    s, b, _ = req(port, "GET", f"/api/episodes/{epid}/comments?per_page=5")
    check(f"{t} comments list", (s, b["items"][0]["id"]), (200, c1["id"]))

    # watchlist, progress, history
    check(f"{t} watchlist add", req(port, "PUT", "/api/me/watchlist/16498", {"status": "watching"}, token)[:2],
          (200, {"anime_id": 16498, "status": "watching"}))
    check(f"{t} watchlist bad status -> 422", req(port, "PUT", "/api/me/watchlist/16498", {"status": "x"}, token)[0], 422)
    s, wl, _ = req(port, "GET", "/api/me/watchlist", token=token)
    check(f"{t} watchlist list", [(a["id"], a["list_status"]) for a in wl], [(16498, "watching")])
    check(f"{t} detail shows my list status", req(port, "GET", "/api/anime/16498", token=token)[1]["my_list_status"], "watching")
    s, b, _ = req(port, "POST", "/api/me/progress", {"episode_id": eps[1]["id"], "position_sec": 300}, token)
    check(f"{t} save progress", (s, b["progress_sec"], b["completed"]), (200, 300, False))
    s, b, _ = req(port, "POST", "/api/me/progress", {"episode_id": epid, "position_sec": 86000}, token)
    check(f"{t} progress near the end marks completed", (b["progress_sec"], b["completed"]), (eps[0]["duration_sec"], True))
    check(f"{t} progress le=86400 / ge=0 -> 422",
          req(port, "POST", "/api/me/progress", {"episode_id": epid, "position_sec": -1}, token)[0], 422)
    check(f"{t} progress unknown episode -> 404",
          req(port, "POST", "/api/me/progress", {"episode_id": 999999999, "position_sec": 1}, token)[0], 404)
    s, cw, _ = req(port, "GET", "/api/me/continue-watching", token=token)
    check(f"{t} continue watching", [(x["episode_id"], x["progress_sec"]) for x in cw], [(eps[1]["id"], 300)])
    s, hist, _ = req(port, "GET", "/api/me/history", token=token)
    check(f"{t} history", (hist["total"], {x["episode_id"] for x in hist["items"]}), (2, {epid, eps[1]["id"]}))
    check(f"{t} episode shows my progress", req(port, "GET", f"/api/episodes/{eps[1]['id']}", token=token)[1]["progress_sec"], 300)
    check(f"{t} watchlist remove", req(port, "DELETE", "/api/me/watchlist/16498", token=token)[0], 200)
    s, me, _ = req(port, "GET", "/api/me", token=token)
    check(f"{t} /me counters", (me["watchlist_count"], me["episodes_watched"], me["review_count"]), (0, 1, 1))
    s, b, _ = req(port, "GET", f"/api/users/{user['username']}")
    check(f"{t} public profile", (s, b["review_count"], "email" in b), (200, 1, False))


GET_PATHS = [
    "/api/health", "/api/home", "/api/genres", "/api/studios?limit=20", "/api/schedule",
    "/api/anime", "/api/anime?page=3&per_page=10", "/api/anime?q=one&sort=title", "/api/anime?genre=Romance&genre=Drama",
    "/api/anime?status=FINISHED&type=MOVIE&sort=newest", "/api/anime?year=2019&sort=episodes", "/api/anime?studio=MAPPA",
    "/api/anime/16498", "/api/anime/1", "/api/anime/16498/episodes", "/api/anime/21/episodes", "/api/anime/16498/related",
    "/api/anime/16498/reviews?page=2&per_page=3", "/api/episodes/1", "/api/episodes/1038/comments?per_page=50",
    "/api/users/malee_senpai001", "/api/anime/999999999", "/api/episodes/999999999", "/api/users/nobody",
]


def event_http_tests(t: str, port: int, token: str | None) -> None:
    """POST /api/events, the written counters, GET /api/trending/today."""
    before = req(port, "GET", "/api/_events")[1]["written"]
    evs = [{"type": "view", "anime_id": 16498}] * 3 + [{"type": "watch", "anime_id": 16498, "episode_id": 1, "seconds": 15},
                                                      {"type": "click", "anime_id": 21}, {"type": "view", "anime_id": 999999999}]
    s, b, _ = req(port, "POST", "/api/events", {"events": evs}, token=token)
    check(f"{t} events: 202, unknown anime ignored", (s, b), (202, {"accepted": 5, "ignored": 1}))
    bad = [{"events": []}, {"events": [{"type": "view", "anime_id": 1}] * 101}, {"events": [{"type": "like", "anime_id": 1}]},
           {"events": [{"type": "watch", "anime_id": 1, "seconds": 99999}]}, {"events": [{"type": "view", "anime_id": 0}]}, {}]
    check(f"{t} events: bad batches -> 422", [req(port, "POST", "/api/events", x)[0] for x in bad], [422] * len(bad))
    for _ in range(40):  # written within about a second
        time.sleep(0.25)
        st = req(port, "GET", "/api/_events")[1]
        if st["written"] - before >= 5 and st["pending"] == 0:
            break
    check(f"{t} events: written in a batch", (st["written"] - before >= 5, st["pending"], st["failures"]), (True, 0, 0))
    s, top, _ = req(port, "GET", "/api/trending/today?limit=50")
    aot = next((a for a in top if a["id"] == 16498), None)
    check(f"{t} trending today counts the views", (s, aot is not None and aot["views"] >= 3, aot and aot["watch_seconds"] >= 15),
          (200, True, True))


def sink_tests() -> None:
    """EventSink without a server: batching, retry while the database fails, backpressure, and
    nothing lost at shutdown."""
    import datetime as dt

    import events

    class FakeDB:
        kind = "fake"

        def __init__(self, fail_first=0, delay=0.0):
            self.rows, self.daily, self.calls, self.fail_first, self.delay = [], [], 0, fail_first, delay

        async def start(self):
            pass

        async def stop(self):
            pass

        async def write_events(self, insert, rows, upsert, daily):
            import asyncio

            self.calls += 1
            if self.calls <= self.fail_first:
                raise ConnectionError("database down")
            await asyncio.sleep(self.delay)
            self.rows += rows
            self.daily += daily

    def rows(n, anime=1):
        now = dt.datetime(2026, 12, 20, 12, tzinfo=dt.timezone.utc)
        return [(now, 1, anime + i % 3, None, None, 0) for i in range(n)]

    old = events.FLUSH_SECONDS, events.BATCH, events.MAX_BUFFER
    events.FLUSH_SECONDS, events.BATCH, events.MAX_BUFFER = 0.1, 100, 1000
    try:
        db = FakeDB()
        sink = events.EventSink(db)
        sink.start()
        for _ in range(10):
            sink.add(rows(50))
        time.sleep(0.6)
        check("sink: 500 events written in batches of at most 100", (len(db.rows), db.calls <= 10, sink.pending()), (500, True, 0))
        check("sink: daily totals add up", sum(r[2] for r in db.daily), 500)
        sink.stop()

        db = FakeDB(fail_first=3)
        sink = events.EventSink(db)
        sink.start()
        sink.add(rows(200))
        time.sleep(0.4)
        mid = (len(db.rows), sink.pending())
        for _ in range(40):
            time.sleep(0.25)
            if len(db.rows) == 200:
                break
        check("sink: database down -> events kept, then written after retries", (mid, len(db.rows), sink.stats["failures"]),
              ((0, 200), 200, 3))
        sink.stop()

        db = FakeDB(fail_first=10**9)  # never recovers
        sink = events.EventSink(db)
        sink.start()
        accepted = [sink.add(rows(100)) for _ in range(12)]
        check("sink: full buffer refuses new events (-> 503)", (accepted.count(True), accepted.count(False), sink.stats["rejected"]),
              (10, 2, 200))
        events.SHUTDOWN_SECONDS, old_sd = 0.5, events.SHUTDOWN_SECONDS
        t0 = time.time()
        sink.stop()
        events.SHUTDOWN_SECONDS = old_sd
        check("sink: stop() gives up after the shutdown window when the database stays down", time.time() - t0 < 5, True)

        db = FakeDB(delay=0.05)
        sink = events.EventSink(db)
        sink.start()
        for _ in range(9):
            sink.add(rows(100))
        sink.stop()  # right away: most events are still buffered
        check("sink: stop() writes everything still buffered", (len(db.rows), sink.pending()), (900, 0))
        check("sink: no new events after stop()", sink.add(rows(1)), False)
    finally:
        events.FLUSH_SECONDS, events.BATCH, events.MAX_BUFFER = old


def compare(port_a: int, port_b: int) -> None:
    for path in GET_PATHS:
        a, b = req(port_a, "GET", path)[:2], req(port_b, "GET", path)[:2]
        check(f"[same] {path}", a, b)


def password_tests() -> None:
    import auth

    new = auth.hash_password("pw-1")
    old = auth.hash_password_pbkdf2("pw-1")
    check("scrypt hash verifies", (new.split("$")[0], auth.verify_password("pw-1", new), auth.verify_password("pw-2", new)),
          ("scrypt", True, False))
    check("old PBKDF2 hash still verifies", (auth.verify_password("pw-1", old), auth.verify_password("pw-2", old)), (True, False))
    check("PBKDF2 needs rehash, current scrypt does not", (auth.needs_rehash(old), auth.needs_rehash(new)), (True, False))
    check("malformed hashes are rejected", [auth.verify_password("x", h) for h in ("", "scrypt$1", "md5$x$y")], [False] * 3)


def main() -> None:
    password_tests()
    sink_tests()
    tmp = Path(tempfile.mkdtemp(prefix="anime-test-"))
    servers = []
    try:
        urls = {}
        for kind in ("salama", "fastapi"):
            if IS_PG:
                urls[kind] = SOURCE_DB
            else:
                dst = tmp / f"{kind}.db"
                src = sqlite3_backup(SOURCE_DB, dst)
                urls[kind] = str(src)
        ports = {"salama": 8421, "fastapi": 8422}
        for kind in ("salama", "fastapi"):
            servers.append(start(kind, ports[kind], urls[kind]))
        # compare first, before the functional tests add rows
        compare(ports["salama"], ports["fastapi"])
        functional("salama", ports["salama"])
        functional("fastapi", ports["fastapi"])
        if not IS_PG:
            import sqlite3

            with sqlite3.connect(urls["salama"]) as c:
                h = c.execute("SELECT password_hash FROM users WHERE username = 'malee_senpai001'").fetchone()[0]
            check("login replaced the seeded PBKDF2 hash with scrypt", h.split("$")[0], "scrypt")
    finally:
        for p in servers:
            stop(p)
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{passes} passed, {len(failures)} failed" + (f": {failures}" if failures else ""))
    sys.exit(1 if failures else 0)


def sqlite3_backup(src: str, dst: Path) -> Path:
    import sqlite3

    if not Path(src).exists():
        sys.exit(f"{src} not found: run  python load_db.py  first")
    with sqlite3.connect(src) as a, sqlite3.connect(dst) as b:
        a.backup(b)
    return dst


if __name__ == "__main__":
    main()
