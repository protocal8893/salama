"""One page, five ways to load its related rows (see nplus1.py): python loadtest/nplus1_app.py PORT

The page: N popular anime, each with its studios, its three newest reviews and their authors.
/loop and /gather are the N+1 mistake, /children and /loader the two cures in salama, /sql does it
all in one hand-written statement. All five answer the same JSON.
"""
import asyncio
import os
import sys

from salama import Postgres, Salama

app = Salama()
db = Postgres(os.environ.get("ANIME_DB", "postgresql://bench:bench@127.0.0.1:5432/anime"), max_size=20)
queries = [0]
_q = db._q


def counted(*a):  # single event loop thread (loops=1 below), so a plain counter is exact
    queries[0] += 1
    return _q(*a)


db._q = counted

PAGE = "SELECT id, title, score FROM anime ORDER BY popularity LIMIT $1"
STUDIOS = "SELECT s.name FROM anime_studios x JOIN studios s ON s.id = x.studio_id WHERE x.anime_id = $1 ORDER BY s.name"
STUDIOS_ALL = ("SELECT x.anime_id, s.name FROM anime_studios x JOIN studios s ON s.id = x.studio_id "
               "WHERE x.anime_id = ANY($1) ORDER BY s.name")
REVIEWS = "SELECT id, user_id, rating, text FROM reviews WHERE anime_id = $1 ORDER BY created_at DESC, id DESC LIMIT 3"
# "the newest three of each": LATERAL runs the small indexed query once per id, inside the server
REVIEWS_ALL = ("SELECT k.anime_id, r.* FROM unnest($1::int[]) AS k(anime_id) CROSS JOIN LATERAL ("
               "SELECT id, user_id, rating, text FROM reviews WHERE anime_id = k.anime_id "
               "ORDER BY created_at DESC, id DESC LIMIT 3) r")
USER = "SELECT id, username FROM users WHERE id = $1"
USERS = "SELECT id, username FROM users WHERE id = ANY($1)"

studios_of = db.loader(STUDIOS_ALL, key="anime_id", many=True)
reviews_of = db.loader(REVIEWS_ALL, key="anime_id", many=True)
user_by_id = db.loader(USERS)


def shape(a: dict, studios: list, reviews: list, users: list) -> dict:
    return {**a, "studios": [s["name"] for s in studios],
            "reviews": [{"id": r["id"], "rating": r["rating"], "text": r["text"], "by": u["username"]}
                        for r, u in zip(reviews, users)]}


@app.get("/loop")
async def loop_(n: int = 24) -> list:
    out = []
    for a in await db.fetch(PAGE, n):
        reviews = await db.fetch(REVIEWS, a["id"])
        users = [await db.fetchrow(USER, r["user_id"]) for r in reviews]
        out.append(shape(a, await db.fetch(STUDIOS, a["id"]), reviews, users))
    return out


@app.get("/gather")
async def gather(n: int = 24) -> list:
    async def one(a):
        studios, reviews = await asyncio.gather(db.fetch(STUDIOS, a["id"]), db.fetch(REVIEWS, a["id"]))
        users = await asyncio.gather(*(db.fetchrow(USER, r["user_id"]) for r in reviews))
        return shape(a, studios, reviews, users)
    return await asyncio.gather(*map(one, await db.fetch(PAGE, n)))


@app.get("/loader")
async def loader(n: int = 24) -> list:
    async def one(a):  # the same code as /gather, with loaders in place of queries
        studios, reviews = await asyncio.gather(studios_of.load(a["id"]), reviews_of.load(a["id"]))
        return shape(a, studios, reviews, await user_by_id.load_many(r["user_id"] for r in reviews))
    return await asyncio.gather(*map(one, await db.fetch(PAGE, n)))


@app.get("/children")
async def children(n: int = 24) -> list:
    page = await db.fetch(PAGE, n)
    await db.fetch_children(page, "studios", STUDIOS_ALL, key="anime_id")
    await db.fetch_children(page, "reviews", REVIEWS_ALL, key="anime_id")
    ids = list({r["user_id"] for a in page for r in a["reviews"]})
    users = {u["id"]: u for u in await db.fetch(USERS, ids)} if ids else {}
    return [shape(a, a["studios"], a["reviews"], [users[r["user_id"]] for r in a["reviews"]]) for a in page]


SQL = """SELECT a.id, a.title, a.score,
  (SELECT coalesce(jsonb_agg(s.name ORDER BY s.name), '[]') FROM anime_studios x JOIN studios s ON s.id = x.studio_id
   WHERE x.anime_id = a.id) AS studios,
  (SELECT coalesce(jsonb_agg(jsonb_build_object('id', r.id, 'rating', r.rating, 'text', r.text, 'by', u.username)
                             ORDER BY r.created_at DESC, r.id DESC), '[]')
   FROM (SELECT * FROM reviews WHERE anime_id = a.id ORDER BY created_at DESC, id DESC LIMIT 3) r
   JOIN users u ON u.id = r.user_id) AS reviews
FROM anime a ORDER BY a.popularity LIMIT $1"""


@app.get("/sql")
async def sql(n: int = 24):
    return await db.fetch_json(SQL, n)


@app.get("/queries")
async def count() -> int:
    return queries[0]


if __name__ == "__main__":
    app.run("127.0.0.1", int(sys.argv[1]), loops=1)
