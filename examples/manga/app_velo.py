"""Manga reading site on veloapi.

    python app_velo.py [PORT]                       # http://127.0.0.1:8100
    MANGA_IMAGES=static python app_velo.py          # original page files, no image pipeline (comparison)
"""
import contextlib
import os
import sys

import veloapi
from veloapi import Velo

import pages
import routes
from db import DB


@contextlib.asynccontextmanager
async def lifespan(_app):
    await DB.start()
    yield
    await DB.stop()


CACHE = os.environ.get("MANGA_CACHE", "1") != "0"
app = Velo(title="Yomu manga API (veloapi)", version="0.1.0", lifespan=lifespan)
app.include_router(routes.make_router(veloapi, cache=CACHE, invalidate=lambda **kw: app.cache.invalidate(**kw)))

if pages.MODE == "velo":
    # pages and covers: resized for the screen, AVIF/WebP for browsers that take them, cached
    app.images("/pages", directory=str(pages.PAGES_DIR), cache_dir=".image-cache/pages", memory_mb=256)
    if pages.COVERS_DIR.is_dir():
        app.images("/covers", directory=str(pages.COVERS_DIR), cache_dir=".image-cache/covers")
    if pages.BANNERS_DIR.is_dir():
        app.images("/banners", directory=str(pages.BANNERS_DIR), cache_dir=".image-cache/banners")
    if os.environ.get("MANGA_REMOTE_COVERS", "1") != "0":
        app.images("/img", sources=["s4.anilist.co"], cache_dir=".image-cache/remote")
else:
    app.mount_static("/static/pages", str(pages.PAGES_DIR))
    if pages.COVERS_DIR.is_dir():
        app.mount_static("/static/covers", str(pages.COVERS_DIR))
    if pages.BANNERS_DIR.is_dir():
        app.mount_static("/static/banners", str(pages.BANNERS_DIR))
app.mount_static("/", "web")
app.add_gzip(minimum_size=1000)

if __name__ == "__main__":
    app.run(os.environ.get("HOST", "127.0.0.1"), int(sys.argv[1]) if len(sys.argv) > 1 else 8100,
            workers=int(os.environ.get("WORKERS", "1")))
