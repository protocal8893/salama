"""Flash-sale shop on salama.

    python app_salama.py [PORT]          # http://127.0.0.1:8600/docs
    WORKERS=4 python app_salama.py       # 4 processes (Python 3.14); on 3.14t one process uses all cores
"""
import contextlib
import os
import sys

import salama
from salama import Salama

import routes
from db import PSP_POOL_SIZE, SCHEMA, make_db

db = make_db("rust")
psp = make_db("rust", PSP_POOL_SIZE)  # the mock payment provider (an outside service in real life)


@contextlib.asynccontextmanager
async def lifespan(_app):
    await db.start()
    await psp.start()
    yield
    await psp.stop()
    await db.stop()


app = Salama(title="Flash sale (salama)", version="0.1.0", lifespan=lifespan)
app.include_router(routes.make_router(salama, db, psp, cache=os.environ.get("FS_CACHE", "1") != "0"))


async def create_schema() -> None:
    from salama import Postgres
    from db import URL

    pg = Postgres(URL, max_size=1)
    try:
        for stmt in SCHEMA.split(";"):
            if stmt.strip():
                await pg.execute(stmt)
    finally:
        pg.close()


if __name__ == "__main__":
    import asyncio

    asyncio.run(create_schema())  # once, before any worker starts
    app.run(os.environ.get("HOST", "127.0.0.1"), int(sys.argv[1]) if len(sys.argv) > 1 else 8600,
            workers=int(os.environ.get("WORKERS", "1")), threads=int(os.environ.get("THREADS", "0")),
            loops=int(os.environ.get("LOOPS", "0")))
