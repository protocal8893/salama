"""Routes of the semantic search API, written once for both frameworks (like ../anime/routes.py).

SEM_HANDLER=def    plain functions (veloapi runs them on its Rust threads, FastAPI in its thread pool)
SEM_HANDLER=async  async functions that run the model with asyncio.to_thread
"""
import asyncio
import os
from typing import Literal

import catalog

HANDLER = os.environ.get("SEM_HANDLER", "def")


def make_router(fw, cache: bool = False):
    APIRouter, HTTPException, Query = fw.APIRouter, fw.HTTPException, fw.Query
    api = APIRouter(prefix="/api")
    # veloapi answers repeated GETs from its Rust cache; FastAPI has no built-in cache
    C = {"cache": 300} if cache and fw.__name__ == "veloapi" else {}

    def search_impl(q: str, k: int, mode: str) -> dict:
        q = q.strip()
        if not q:
            raise HTTPException(422, "q is empty")
        ix = catalog.index()
        return {"query": q, "mode": mode, "model": ix.embedder.name, "items": ix.search(q, k, hybrid=mode == "hybrid")}

    def similar_impl(anime_id: int, k: int) -> dict:
        items = catalog.index().similar(anime_id, k)
        if items is None:
            raise HTTPException(404, "Anime not found")
        return {"id": anime_id, "items": items}

    @api.get("/health", tags=["meta"])
    def health() -> dict:
        ix = catalog.index()
        return {"ok": True, "anime": len(ix.anime), "model": ix.embedder.name, "dim": int(ix.matrix.shape[1]),
                "handler": HANDLER, "pid": os.getpid()}

    if HANDLER == "async":
        @api.get("/search/semantic", tags=["search"], **C)
        async def search(q: str = Query(..., min_length=1, max_length=500), k: int = Query(10, ge=1, le=50),
                         mode: Literal["semantic", "hybrid"] = "semantic") -> dict:
            """Anime whose description matches the meaning of `q` (any language the model knows)."""
            return await asyncio.to_thread(search_impl, q, k, mode)

        @api.get("/similar/{anime_id}", tags=["search"], **C)
        async def similar(anime_id: int, k: int = Query(10, ge=1, le=50)) -> dict:
            """Anime closest to this one."""
            return await asyncio.to_thread(similar_impl, anime_id, k)
    else:
        @api.get("/search/semantic", tags=["search"], **C)
        def search(q: str = Query(..., min_length=1, max_length=500), k: int = Query(10, ge=1, le=50),
                   mode: Literal["semantic", "hybrid"] = "semantic") -> dict:
            """Anime whose description matches the meaning of `q` (any language the model knows)."""
            return search_impl(q, k, mode)

        @api.get("/similar/{anime_id}", tags=["search"], **C)
        def similar(anime_id: int, k: int = Query(10, ge=1, le=50)) -> dict:
            """Anime closest to this one."""
            return similar_impl(anime_id, k)

    return api
