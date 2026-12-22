"""Build the manga database from seed/manga.json (AniList metadata, internal testing only).

    python load_db.py                         # SQLite: manga.db next to this file
    MANGA_DB=postgresql://... python load_db.py
    python load_db.py --users 2000            # also fake readers with bookmarks and reading history

Chapters are made up (AniList has no chapter lists): each title gets its real chapter count when
AniList knows it, otherwise one made from its volumes or status, capped at MAX_CHAPTERS. Each chapter
has 16-24 pages; pages.py maps every page to one of the generated placeholder images.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import random
import re
import sqlite3
import sys
from pathlib import Path

import auth
import queries as Q

HERE = Path(__file__).resolve().parent
SEED = Path(os.environ.get("MANGA_SEED", HERE / "seed" / "manga.json"))
URL = os.environ.get("MANGA_DB", str(HERE / "manga.db"))
IS_PG = URL.startswith(("postgres://", "postgresql://"))
MAX_CHAPTERS = int(os.environ.get("MANGA_MAX_CHAPTERS", "150"))
TAG = re.compile(r"<[^>]+>")
NOW = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)


def iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize(m: dict) -> dict:
    """Accept both the raw AniList GraphQL shape and the flat shape of seed/fetch_manga.py."""
    if "title" in m and isinstance(m["title"], dict):
        return m
    year = lambda d: int(d[:4]) if d else None  # noqa: E731
    return {
        "id": m["id"], "status": m.get("status"), "format": m.get("format"), "chapters": m.get("chapters"),
        "volumes": m.get("volumes"), "genres": m.get("genres"), "description": m.get("description"),
        "title": {"romaji": m.get("title"), "english": m.get("title_english"), "native": m.get("title_native")},
        "authors": m.get("authors"), "averageScore": m.get("average_score"), "popularity": m.get("popularity"),
        "startDate": {"year": year(m.get("start_date"))}, "endDate": {"year": year(m.get("end_date"))},
        # a downloaded file wins over the AniList URL; pages.cover_url() maps it to the local route
        "coverImage": {"extraLarge": m.get("cover_file") or m.get("cover_extra_large") or m.get("cover_large")},
        "bannerImage": m.get("banner_file") or m.get("banner_url"),
    }


def rows(seed: list[dict]):
    rng = random.Random(7)
    manga, chapters, genre_count = [], [], {}
    cid = 0
    for m in map(normalize, seed):
        status = m.get("status")
        n = m.get("chapters") or (m["volumes"] * 9 if m.get("volumes") else None)
        if n is None:
            n = rng.randint(60, 400) if status == "RELEASING" else rng.randint(20, 200)
        n = max(1, min(int(n), MAX_CHAPTERS))
        # releasing titles got a chapter in the last days; finished ones ended years ago
        last = NOW - (dt.timedelta(hours=rng.randint(1, 240)) if status == "RELEASING"
                      else dt.timedelta(days=rng.randint(200, 3000)))
        step = dt.timedelta(days=7 if status == "RELEASING" else rng.choice((7, 14, 30)))
        for k in range(1, n + 1):
            cid += 1
            chapters.append((cid, m["id"], k, f"Chapter {k}", rng.randint(16, 24), iso(last - step * (n - k))))
        genres = m.get("genres") or []
        for g in genres:
            genre_count[g] = genre_count.get(g, 0) + 1
        t = m.get("title") or {}
        title = t.get("english") or t.get("romaji") or t.get("native") or f"Manga {m['id']}"
        authors = ", ".join(dict.fromkeys(a["name"] for a in m.get("authors") or [] if a.get("name")))
        cover = (m.get("coverImage") or {}).get("extraLarge") or (m.get("coverImage") or {}).get("large")
        desc = TAG.sub("", (m.get("description") or "")).strip() or None
        start = (m.get("startDate") or {}).get("year")
        end = (m.get("endDate") or {}).get("year")
        search = " ".join(filter(None, [t.get("romaji"), t.get("english"), t.get("native"), authors])).lower()
        manga.append((m["id"], t.get("romaji") or title, t.get("english"), t.get("native"), desc, status, m.get("format"),
                       start, end, (m.get("averageScore") or 0) / 10 or None, m.get("popularity"), m.get("volumes"),
                       n, authors, ",".join(genres), cover, m.get("bannerImage"), iso(last), search))
    return manga, chapters, sorted(genre_count.items())


def fake_users(count: int, manga: list, chapters: list):
    rng = random.Random(11)
    by_manga: dict[int, list] = {}
    for c in chapters:
        by_manga.setdefault(c[1], []).append(c)
    pw = auth.hash_password("password123")  # one hash for all fake readers (hashing is slow on purpose)
    users, marks, progress = [], [], []
    ids = [m[0] for m in manga]
    weights = [max(1, m[10] or 1) for m in manga]
    for uid in range(1, count + 1):
        users.append((uid, f"reader{uid}", pw, iso(NOW - dt.timedelta(days=rng.randint(1, 900)))))
        for mid in set(rng.choices(ids, weights, k=rng.randint(1, 12))):
            if rng.random() < .5:
                marks.append((uid, mid, iso(NOW - dt.timedelta(days=rng.randint(0, 300)))))
            ch = rng.choice(by_manga[mid])
            progress.append((uid, mid, ch[0], rng.randint(1, ch[4]), iso(NOW - dt.timedelta(minutes=rng.randint(1, 400000)))))
    return users, marks, progress


INSERTS = {
    "manga": "INSERT INTO manga VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19)",
    "genres": "INSERT INTO genres VALUES ($1,$2)",
    "chapters": "INSERT INTO chapters VALUES ($1,$2,$3,$4,$5,$6)",
    "users": "INSERT INTO users (id, username, password_hash, created_at) VALUES ($1,$2,$3,$4)",
    "bookmarks": "INSERT INTO bookmarks VALUES ($1,$2,$3)",
    "progress": "INSERT INTO progress VALUES ($1,$2,$3,$4,$5)",
}


async def load_pg(data: dict) -> None:
    import asyncpg

    c = await asyncpg.connect(URL)
    try:
        async with c.transaction():
            await c.execute("DROP TABLE IF EXISTS progress, bookmarks, chapters, genres, manga, users CASCADE")
            for sql in [Q.USERS_PG] + Q.SCHEMA:
                await c.execute(sql)
            for table, data_rows in data.items():
                await c.executemany(INSERTS[table], data_rows)
            await c.execute("SELECT setval(pg_get_serial_sequence('users', 'id'), (SELECT coalesce(max(id), 0) + 1 FROM users), false)")
        await c.execute("ANALYZE")
    finally:
        await c.close()


def load_sqlite(data: dict) -> None:
    if Path(URL).exists():
        Path(URL).unlink()
    c = sqlite3.connect(URL)
    c.execute("PRAGMA journal_mode=WAL")
    for sql in [Q.USERS_SQLITE] + Q.SCHEMA:
        c.execute(sql)
    for table, data_rows in data.items():
        c.executemany(re.sub(r"\$(\d+)", r"?\1", INSERTS[table]), data_rows)
    c.commit()
    c.execute("ANALYZE")
    c.close()


def main() -> None:
    if not SEED.exists():
        raise SystemExit(f"{SEED} not found (AniList metadata, see README)")
    seed = json.loads(SEED.read_text(encoding="utf-8"))
    if isinstance(seed, dict):
        seed = seed.get("manga") or seed.get("items") or []
    manga, chapters, genres = rows(seed)
    n_users = int(sys.argv[sys.argv.index("--users") + 1]) if "--users" in sys.argv else 0
    users, marks, progress = fake_users(n_users, manga, chapters) if n_users else ([], [], [])
    data = {"manga": manga, "genres": genres, "chapters": chapters, "users": users, "bookmarks": marks, "progress": progress}
    if IS_PG:
        asyncio.run(load_pg(data))
    else:
        load_sqlite(data)
    print(f"{len(manga)} manga, {len(chapters)} chapters, {sum(c[4] for c in chapters)} pages, "
          f"{len(users)} readers -> {'Postgres' if IS_PG else URL}")


if __name__ == "__main__":
    main()
