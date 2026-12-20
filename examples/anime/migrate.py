"""Bring a database made by an older load_db.py up to date (SQLite file or Postgres URL in ANIME_DB).

    python migrate.py            # show what would change
    python migrate.py --apply    # change it

Changes:
  * one review per user and anime: duplicate reviews are removed (the newest one is kept) and a
    UNIQUE index is added, so posting a review again replaces the old one.
"""
import argparse
import asyncio
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
URL = os.environ.get("ANIME_DB", str(HERE / "anime.db"))

COUNT_DUPS = ("SELECT count(*) FROM reviews r WHERE EXISTS (SELECT 1 FROM reviews n WHERE n.user_id = r.user_id "
              "AND n.anime_id = r.anime_id AND (n.created_at > r.created_at OR (n.created_at = r.created_at AND n.id > r.id)))")
DELETE_DUPS = COUNT_DUPS.replace("SELECT count(*) FROM reviews r WHERE", "DELETE FROM reviews WHERE id IN (SELECT r.id FROM reviews r WHERE") + ")"
INDEX = "CREATE UNIQUE INDEX IF NOT EXISTS reviews_user_anime ON reviews (user_id, anime_id)"


def sqlite(apply: bool) -> None:
    import sqlite3

    c = sqlite3.connect(URL, isolation_level=None)
    dups = c.execute(COUNT_DUPS).fetchone()[0]
    print(f"{URL}: {dups} duplicate reviews")
    if apply:
        c.execute("BEGIN IMMEDIATE")
        c.execute(DELETE_DUPS)
        c.execute(INDEX)
        c.execute("COMMIT")
        print("applied")


async def postgres(apply: bool) -> None:
    import asyncpg

    c = await asyncpg.connect(URL)
    try:
        dups = await c.fetchval(COUNT_DUPS)
        print(f"Postgres: {dups} duplicate reviews")
        if apply:
            async with c.transaction():
                await c.execute(DELETE_DUPS)
                await c.execute(INDEX)
            print("applied")
    finally:
        await c.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    if URL.startswith(("postgres://", "postgresql://")):
        asyncio.run(postgres(a.apply))
    else:
        sqlite(a.apply)
    if not a.apply:
        print("nothing changed (add --apply)")
