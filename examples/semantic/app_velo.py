"""Semantic anime search on veloapi.

    python app_velo.py [port]          (default 8010)
    WORKERS=4 / THREADS=8              processes / Rust threads per process
    SEM_CACHE=1                        answer repeated queries from veloapi's Rust cache (300 s)
    SEM_HANDLER=def|async              see routes.py
    SEM_MODEL=hash                     tiny stand-in model, for tests (see embed.py)

The model and the embeddings are loaded at start-up (30-60 s here, ~1 GB per process), not on the first request.
"""
import contextlib
import os
import sys

import veloapi
from veloapi import Velo

import catalog
import routes



@contextlib.asynccontextmanager
async def lifespan(_app):
    # in each serving process (not in the master of workers=N, which only hands out connections):
    # the model is ~1 GB in memory per process
    catalog.index()
    yield


app = Velo(title="Semantic anime search (veloapi)", lifespan=lifespan)
app.include_router(routes.make_router(veloapi, cache=os.environ.get("SEM_CACHE") == "1"))

if __name__ == "__main__":
    app.run(os.environ.get("HOST", "127.0.0.1"), int(sys.argv[1]) if len(sys.argv) > 1 else 8010,
            workers=int(os.environ.get("WORKERS", "1")), threads=int(os.environ.get("THREADS", "0")))
