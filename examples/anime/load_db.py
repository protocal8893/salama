"""Create the anime database and load the seed data.

    python load_db.py                      # SQLite file anime.db (or ANIME_DB) from seed/*.json
    python load_db.py --scale 12 --users 20000 --history 1000000
                                           # load-test size: ~3,000 anime, ~45k episodes
    ANIME_DB=postgresql://bench:bench@127.0.0.1:5432/anime python load_db.py

Existing tables are dropped first. --scale N adds N-1 synthetic copies of every anime (titles get
"(Demo k)"), with their episodes, reviews and comments; --users and --history top the users and
watch history up to those totals with synthetic rows. Same options give the same data.
Seed data: see seed/NOTICE.md (internal testing only).
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import random
import sqlite3
import sys
import time
from pathlib import Path

import auth
import db

HERE = Path(__file__).resolve().parent
SEED = HERE / "seed"

SCHEMA = """
CREATE TABLE anime (
    id INTEGER PRIMARY KEY, anilist_id INTEGER, title TEXT NOT NULL, title_english TEXT, title_japanese TEXT,
    synopsis TEXT, type TEXT, status TEXT, season TEXT, year INTEGER, score DOUBLE PRECISION, popularity INTEGER,
    members INTEGER, episodes_total INTEGER, duration_min INTEGER, aired_from {DATE}, airing_day INTEGER,
    simulcast BOOLEAN NOT NULL DEFAULT FALSE, poster_url TEXT, trailer_youtube_id TEXT,
    trailer_ok BOOLEAN NOT NULL DEFAULT FALSE, genres_text TEXT NOT NULL DEFAULT '', studios_text TEXT NOT NULL DEFAULT '',
    search_text TEXT NOT NULL DEFAULT '');
CREATE TABLE genres (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
CREATE TABLE anime_genres (anime_id INTEGER NOT NULL REFERENCES anime(id) ON DELETE CASCADE,
    genre_id INTEGER NOT NULL REFERENCES genres(id), PRIMARY KEY (anime_id, genre_id));
CREATE TABLE studios (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
CREATE TABLE anime_studios (anime_id INTEGER NOT NULL REFERENCES anime(id) ON DELETE CASCADE,
    studio_id INTEGER NOT NULL REFERENCES studios(id), PRIMARY KEY (anime_id, studio_id));
CREATE TABLE episodes (id {ID}, anime_id INTEGER NOT NULL REFERENCES anime(id) ON DELETE CASCADE,
    number INTEGER NOT NULL, title TEXT NOT NULL, duration_sec INTEGER NOT NULL, aired_at {TS},
    youtube_id TEXT NOT NULL, views INTEGER NOT NULL DEFAULT 0, UNIQUE (anime_id, number));
CREATE TABLE users (id {ID}, username TEXT NOT NULL UNIQUE, display_name TEXT NOT NULL, email TEXT UNIQUE,
    password_hash TEXT NOT NULL, lang TEXT NOT NULL DEFAULT 'th', created_at {TS} NOT NULL);
CREATE TABLE watchlist (user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    anime_id INTEGER NOT NULL REFERENCES anime(id) ON DELETE CASCADE, status TEXT NOT NULL,
    added_at {TS} NOT NULL, PRIMARY KEY (user_id, anime_id));
CREATE TABLE watch_history (id {ID}, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    episode_id INTEGER NOT NULL REFERENCES episodes(id) ON DELETE CASCADE, progress_sec INTEGER NOT NULL,
    completed BOOLEAN NOT NULL DEFAULT FALSE, watched_at {TS} NOT NULL, UNIQUE (user_id, episode_id));
CREATE TABLE reviews (id {ID}, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    anime_id INTEGER NOT NULL REFERENCES anime(id) ON DELETE CASCADE,
    rating INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 10), text TEXT NOT NULL, created_at {TS} NOT NULL);
CREATE TABLE comments (id {ID}, episode_id INTEGER NOT NULL REFERENCES episodes(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, parent_id INTEGER REFERENCES comments(id) ON DELETE CASCADE,
    text TEXT NOT NULL, created_at {TS} NOT NULL);
"""

INDEXES = """
CREATE INDEX anime_popularity ON anime (popularity);
CREATE INDEX anime_score ON anime (score DESC);
CREATE INDEX anime_status ON anime (status, popularity);
CREATE INDEX anime_year ON anime (year DESC, popularity);
CREATE INDEX anime_title ON anime (title, id);
CREATE INDEX anime_aired ON anime (aired_from DESC, popularity);
CREATE INDEX anime_genres_genre ON anime_genres (genre_id, anime_id);
CREATE INDEX anime_studios_studio ON anime_studios (studio_id, anime_id);
CREATE INDEX episodes_aired ON episodes (aired_at DESC, id DESC);
CREATE INDEX reviews_anime ON reviews (anime_id, created_at DESC);
CREATE INDEX reviews_user ON reviews (user_id, created_at DESC);
CREATE UNIQUE INDEX reviews_user_anime ON reviews (user_id, anime_id);
CREATE INDEX comments_episode ON comments (episode_id, created_at DESC);
CREATE INDEX watch_history_user ON watch_history (user_id, watched_at DESC);
CREATE INDEX watchlist_user ON watchlist (user_id, added_at DESC);
"""

TABLES = ["comments", "reviews", "watch_history", "watchlist", "users", "episodes", "anime_studios", "studios",
          "anime_genres", "genres", "anime"]

COLUMNS = {
    "anime": ["id", "anilist_id", "title", "title_english", "title_japanese", "synopsis", "type", "status", "season",
              "year", "score", "popularity", "members", "episodes_total", "duration_min", "aired_from", "airing_day",
              "simulcast", "poster_url", "trailer_youtube_id", "trailer_ok", "genres_text", "studios_text",
              "search_text"],
    "genres": ["id", "name"],
    "anime_genres": ["anime_id", "genre_id"],
    "studios": ["id", "name"],
    "anime_studios": ["anime_id", "studio_id"],
    "episodes": ["id", "anime_id", "number", "title", "duration_sec", "aired_at", "youtube_id", "views"],
    "users": ["id", "username", "display_name", "email", "password_hash", "lang", "created_at"],
    "watchlist": ["user_id", "anime_id", "status", "added_at"],
    "watch_history": ["id", "user_id", "episode_id", "progress_sec", "completed", "watched_at"],
    "reviews": ["id", "user_id", "anime_id", "rating", "text", "created_at"],
    "comments": ["id", "episode_id", "user_id", "parent_id", "text", "created_at"],
}

DEMO_PASSWORD = "demo1234"  # every seeded user; test data only
THAI_FIRST = ["สมชาย", "สมหญิง", "อนันต์", "ปิยะ", "กมล", "ธนา", "นภา", "วรรณ", "ศิริ", "อรุณ", "ชลธิชา", "ณัฐ"]
EN_FIRST = ["Alex", "Sam", "Jamie", "Taylor", "Jordan", "Casey", "Riley", "Morgan", "Avery", "Quinn", "Drew", "Kai"]
LAST = ["Demo", "Test", "Sample", "Mock", "Trial"]


def ts(text: str | None) -> dt.datetime | None:
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00")) if text else None


def build(scale: int, users_total: int, history_total: int, seed: int) -> dict[str, list[tuple]]:
    rng = random.Random(seed)
    anime_src = json.loads((SEED / "anime.json").read_text(encoding="utf-8"))
    gen = json.loads((SEED / "generated.json").read_text(encoding="utf-8"))
    rows: dict[str, list[tuple]] = {t: [] for t in COLUMNS}

    genre_ids: dict[str, int] = {}
    studio_ids: dict[str, int] = {}
    for a in anime_src:
        for g in a["genres"]:
            genre_ids.setdefault(g, len(genre_ids) + 1)
        for s in a["studios"]:
            studio_ids.setdefault(s, len(studio_ids) + 1)
    rows["genres"] = [(i, n) for n, i in genre_ids.items()]
    rows["studios"] = [(i, n) for n, i in studio_ids.items()]

    eps_by_anime: dict[int, list[dict]] = {}
    for e in gen["episodes"]:
        eps_by_anime.setdefault(e["anime_mal_id"], []).append(e)
    max_year = max(a["year"] or 0 for a in anime_src)

    next_ep = max(e["id"] for e in gen["episodes"]) + 1
    ep_map: dict[tuple[int, int], int] = {}  # (copy k, original episode id) -> id
    anime_ids: list[int] = []
    for k in range(scale):
        for a in anime_src:
            aid = a["mal_id"] + k * 100_000
            anime_ids.append(aid)
            title = a["title"] if k == 0 else f"{a['title']} (Demo {k + 1})"
            aired = dt.date.fromisoformat(a["aired_from"]) if a["aired_from"] else None
            score = a["score"] if k == 0 or a["score"] is None else round(min(10, max(1, a["score"] + rng.uniform(-1.5, 0.5))), 1)
            rows["anime"].append((
                aid, a.get("anilist_id"), title, a["title_english"], a["title_japanese"], a["synopsis"], a["type"],
                a["status"], a["season"], a["year"], score, a["popularity"] + k * len(anime_src),
                (a["members"] or 0) // (k + 1), a["episodes"], a.get("duration_min"), aired,
                aired.weekday() if aired else None,
                k == 0 and (a["status"] == "RELEASING" or (a["year"] or 0) >= max_year - 4),
                a["poster_url"], a["trailer_youtube_id"] if a.get("trailer_ok") else None, bool(a.get("trailer_ok")),
                ",".join(a["genres"]), ",".join(a["studios"]),
                " ".join(x for x in (title, a["title_english"], a["title_japanese"]) if x).lower()))
            rows["anime_genres"] += [(aid, genre_ids[g]) for g in a["genres"]]
            rows["anime_studios"] += [(aid, studio_ids[s]) for s in dict.fromkeys(a["studios"])]
            for e in eps_by_anime.get(a["mal_id"], []):
                eid = e["id"] if k == 0 else next_ep
                if k:
                    next_ep += 1
                ep_map[(k, e["id"])] = eid
                rows["episodes"].append((eid, aid, e["number"], e["title"], e["duration_sec"], ts(e["aired_at"]),
                                         e["youtube_id"], e["views"] // (k + 1)))

    pw = auth.hash_password(DEMO_PASSWORD, salt=b"anime-demo-salt!")
    for u in gen["users"]:
        rows["users"].append((u["id"], u["username"], u["display_name"], u["email"], pw, u["lang"], ts(u["created_at"])))
    start = dt.datetime(2024, 1, 1, tzinfo=dt.timezone.utc)
    for uid in range(len(gen["users"]) + 1, users_total + 1):
        th = uid % 2 == 0
        first = rng.choice(THAI_FIRST if th else EN_FIRST)
        rows["users"].append((uid, f"user{uid:06d}", f"{first} {rng.choice(LAST)} {uid}", f"user{uid:06d}@example.com",
                              pw, "th" if th else "en", start + dt.timedelta(seconds=rng.randrange(60_000_000))))
    n_users = max(users_total, len(gen["users"]))

    rows["watchlist"] = [(w["user_id"], w["anime_mal_id"], w["status"], ts(w["added_at"])) for w in gen["watchlists"]]
    seen: set[tuple[int, int]] = set()
    for h in gen["watch_history"]:
        if (h["user_id"], h["episode_id"]) in seen:
            continue
        seen.add((h["user_id"], h["episode_id"]))
        rows["watch_history"].append((len(rows["watch_history"]) + 1, h["user_id"], h["episode_id"], h["progress_sec"],
                                      bool(h["completed"]), ts(h["watched_at"])))
    if history_total > len(rows["watch_history"]):
        ep_rows = rows["episodes"]
        now = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
        while len(rows["watch_history"]) < history_total:
            uid = rng.randrange(1, n_users + 1)
            e = ep_rows[rng.randrange(len(ep_rows))]
            if (uid, e[0]) in seen:
                continue
            seen.add((uid, e[0]))
            done = rng.random() < 0.7
            rows["watch_history"].append((len(rows["watch_history"]) + 1, uid, e[0],
                                          e[4] if done else rng.randrange(e[4]), done,
                                          now - dt.timedelta(seconds=rng.randrange(60_000_000))))

    for k in range(scale):
        off_r = k * len(gen["reviews"])
        for r in gen["reviews"]:
            rows["reviews"].append((r["id"] + off_r, r["user_id"], r["anime_mal_id"] + k * 100_000, r["rating"], r["text"],
                                    ts(r["created_at"])))
        off_c = k * len(gen["comments"])
        for c in gen["comments"]:
            rows["comments"].append((c["id"] + off_c, ep_map[(k, c["episode_id"])], c["user_id"],
                                     c["parent_id"] + off_c if c["parent_id"] else None, c["text"], ts(c["created_at"])))
    return rows


def ddl(pg: bool) -> str:
    return SCHEMA.format(ID="BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY" if pg else "INTEGER PRIMARY KEY",
                         TS="TIMESTAMPTZ" if pg else "TEXT", DATE="DATE" if pg else "TEXT")


def load_sqlite(rows: dict[str, list[tuple]]) -> None:
    path = Path(db.URL)
    for suffix in ("", "-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)
    c = sqlite3.connect(path)
    c.executescript(ddl(False))
    for table in reversed(TABLES):
        cols = COLUMNS[table]
        c.executemany(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", rows[table])
    c.executescript(INDEXES)
    c.execute("PRAGMA journal_mode=WAL")
    c.commit()
    c.execute("ANALYZE")
    c.close()


async def load_pg(rows: dict[str, list[tuple]]) -> None:
    import asyncpg

    c = await asyncpg.connect(db.URL)
    try:
        await c.execute("DROP TABLE IF EXISTS " + ", ".join(TABLES) + " CASCADE")
        await c.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
        await c.execute(ddl(True))
        for table in reversed(TABLES):
            await c.copy_records_to_table(table, records=rows[table], columns=COLUMNS[table])
        await c.execute(INDEXES)
        await c.execute("CREATE INDEX anime_search_trgm ON anime USING gin (search_text gin_trgm_ops)")
        for table in ("episodes", "users", "watch_history", "reviews", "comments"):
            await c.execute(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), (SELECT max(id) FROM {table}))")
        await c.execute("ANALYZE")
    finally:
        await c.close()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scale", type=int, default=1, help="copies of every anime (default 1 = seed data only)")
    ap.add_argument("--users", type=int, default=0, help="total users (synthetic users added to reach it)")
    ap.add_argument("--history", type=int, default=0, help="total watch-history rows")
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()
    for f in ("anime.json", "generated.json"):
        if not (SEED / f).exists():
            sys.exit(f"seed/{f} is missing: run the scripts in seed/ first (see seed/README.md)")
    t0 = time.perf_counter()
    rows = build(max(1, args.scale), args.users, args.history, args.seed)
    if db.IS_PG:
        asyncio.run(load_pg(rows))
    else:
        load_sqlite(rows)
    counts = ", ".join(f"{t} {len(rows[t]):,}" for t in ("anime", "episodes", "users", "watch_history", "reviews", "comments"))
    where = db.URL.rsplit("@", 1)[-1] if db.IS_PG else db.URL
    print(f"loaded {counts} into {where} in {time.perf_counter() - t0:.1f}s")


if __name__ == "__main__":
    main()
