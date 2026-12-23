"""salama.Postgres through the server: python tests/app_pg.py PORT DSN"""
import sys

from salama import Postgres, Salama

app = Salama()
db = Postgres(sys.argv[2], max_size=8)


@app.get("/users/{user_id}")
async def user(user_id: int):
    return await db.fetchrow_json("SELECT id, name FROM users WHERE id = $1", user_id)


@app.get("/page")
async def page(limit: int = 3):
    rows = await db.fetch_json("SELECT id, name FROM users ORDER BY id LIMIT $1", limit)
    return {"items": rows, "count": await db.fetchval("SELECT count(*) FROM users")}


@app.get("/dicts")
def dicts_sync() -> dict:
    return {"sync": True}


if __name__ == "__main__":
    app.run("127.0.0.1", int(sys.argv[1]))
