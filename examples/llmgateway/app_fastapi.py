"""The same LLM gateway on FastAPI + httpx (same routes.py, same gateway.py).

    uvicorn app_fastapi:app --port 8701 [--workers 4]
"""
from contextlib import asynccontextmanager

import fastapi
from fastapi import FastAPI

import gateway
import routes


@asynccontextmanager
async def lifespan(_app):
    yield
    await gateway.close_clients()


app = FastAPI(title="LLM gateway (FastAPI)", version="0.1.0", lifespan=lifespan)
app.include_router(routes.make_router(fastapi))
