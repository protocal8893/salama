"""Where page and cover images live.

Page images: seed/pages/p0000.jpg ... (made by gen_pages.py: placeholder black-and-white pages, no
real manga scans). Page k of a chapter maps to one of them, the same one every time.

Covers: seed/covers/<file> when the AniList cover was downloaded (download_covers in seed tools),
otherwise the AniList URL itself.
"""
from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
SEED = Path(os.environ.get("MANGA_SEED_DIR", HERE / "seed"))
PAGES_DIR = SEED / "pages"
COVERS_DIR = SEED / "covers"
BANNERS_DIR = SEED / "banners"
POOL = max(1, len(list(PAGES_DIR.glob("p*.jpg")))) if PAGES_DIR.exists() else 1

# IMAGE_MODE=salama: /img/... through salama's image pipeline (resized, AVIF/WebP)
# IMAGE_MODE=static: the original files from /static/... (what a plain FastAPI app does)
MODE = os.environ.get("MANGA_IMAGES", "salama")


def page_file(manga_id: int, chapter_number: int, page: int) -> str:
    return f"p{(manga_id * 131 + chapter_number * 17 + page * 7) % POOL:04d}.jpg"


def page_url(manga_id: int, chapter_number: int, page: int) -> str:
    name = page_file(manga_id, chapter_number, page)
    return f"/pages/{name}" if MODE == "salama" else f"/static/pages/{name}"


def cover_url(url: str | None, kind: str = "covers") -> str | None:
    if not url:
        return None
    local = Path(urlparse(url).path).name
    if (SEED / kind / local).exists():
        return f"/{kind}/{local}" if MODE == "salama" else f"/static/{kind}/{local}"
    if MODE == "salama":  # fetched once from AniList by salama, then cached
        u = urlparse(url)
        return f"/img/{u.netloc}{u.path}"
    return url
