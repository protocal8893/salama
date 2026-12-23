"""Anime test site on salama.

    python app_salama.py [PORT]                       # http://127.0.0.1:8000
    salama run app_salama.py:app --port 8000 --workers 4
"""
import contextlib
import os
import sys

import salama
from salama import Salama

import events
import routes
from db import DB

@contextlib.asynccontextmanager
async def lifespan(_app):
    # salama enters this on every event loop: one database pool per loop, closed at shutdown
    await DB.start()
    events.SINK.start()  # one writer thread per process (start() is idempotent)
    yield
    events.SINK.stop()  # writes the events still buffered before the process exits
    await DB.stop()


# ANIME_CACHE=0 turns the response cache off (salama answers cached GETs from Rust, see routes.CACHE_TTL)
CACHE = os.environ.get("ANIME_CACHE", "1") != "0"
app = Salama(title="Hanabi anime API (salama)", version="0.1.0", lifespan=lifespan)
app.include_router(routes.make_router(salama, cache=CACHE, invalidate=lambda **kw: app.cache.invalidate(**kw)))


@app.get("/api/_cachestats", tags=["meta"])
def cache_stats() -> dict:
    """This process's response cache counters (for the load test)."""
    return {"pid": os.getpid(), **app.cache.stats()}


# posters: fetched once from AniList's CDN, resized/converted per screen and browser, cached
# (ANIME_IMAGES=0 sends the original AniList URLs instead, for comparison)
if os.environ.get("ANIME_IMAGES", "1") != "0":
    app.images("/img", sources=["s4.anilist.co"], cache_dir=".image-cache")
app.mount_static("/", "web")
app.add_gzip(minimum_size=1000)



if __name__ == "__main__":
    app.run(os.environ.get("HOST", "127.0.0.1"), int(sys.argv[1]) if len(sys.argv) > 1 else 8000,
            workers=int(os.environ.get("WORKERS", "1")), threads=int(os.environ.get("THREADS", "0")),
            loops=int(os.environ.get("LOOPS", "0")))
