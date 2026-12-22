"""The same manga site on FastAPI, for comparison (same routes.py, same SQL).

    uvicorn app_fastapi:app --port 8101 [--workers 4]

Page images are the original files through StaticFiles: FastAPI has no image pipeline, so this is
what a FastAPI site sends unless someone resizes and converts every page by hand.
"""
from contextlib import asynccontextmanager
import os

import fastapi
from fastapi import FastAPI
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles

os.environ.setdefault("MANGA_IMAGES", "static")
import pages  # noqa: E402
import routes  # noqa: E402
from db import DB  # noqa: E402


@asynccontextmanager
async def lifespan(_app):
    await DB.start()
    yield
    await DB.stop()


app = FastAPI(title="Yomu manga API (FastAPI)", version="0.1.0", lifespan=lifespan)
app.include_router(routes.make_router(fastapi))
app.mount("/static/pages", StaticFiles(directory=pages.PAGES_DIR), name="pages")
if pages.COVERS_DIR.is_dir():
    app.mount("/static/covers", StaticFiles(directory=pages.COVERS_DIR), name="covers")
if pages.BANNERS_DIR.is_dir():
    app.mount("/static/banners", StaticFiles(directory=pages.BANNERS_DIR), name="banners")
app.mount("/", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "web"), html=True), name="web")
app.add_middleware(GZipMiddleware, minimum_size=1000)
