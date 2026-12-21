"""The same flash-sale shop on FastAPI + asyncpg (same routes.py, same SQL).

    uvicorn app_fastapi:app --port 8601 [--workers 4]
"""
from contextlib import asynccontextmanager

import fastapi
from fastapi import FastAPI

import routes
from db import PSP_POOL_SIZE, SCHEMA, make_db

db = make_db("asyncpg")
psp = make_db("asyncpg", PSP_POOL_SIZE)  # the mock payment provider (an outside service in real life)


@asynccontextmanager
async def lifespan(_app):
    await db.start()
    await psp.start()
    async with db._pool().acquire() as c:  # CREATE ... IF NOT EXISTS: safe from every worker
        await c.execute("SELECT pg_advisory_lock(424242)")
        try:
            await c.execute(SCHEMA)
        finally:
            await c.execute("SELECT pg_advisory_unlock(424242)")
    yield
    await psp.stop()
    await db.stop()


app = FastAPI(title="Flash sale (FastAPI)", version="0.1.0", lifespan=lifespan)
app.include_router(routes.make_router(fastapi, db, psp))
