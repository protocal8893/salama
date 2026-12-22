"""The manga API, written once in FastAPI style (like the anime example).

make_router(fastapi) and make_router(veloapi) build the same routes on either framework;
app_velo.py and app_fastapi.py only add start-up, images, static files and gzip.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import re
from typing import Literal

from pydantic import BaseModel, Field

import auth
import pages
import queries as Q
from db import DB

Sort = Literal["popularity", "score", "title", "updated", "newest"]
Status = Literal["FINISHED", "RELEASING", "NOT_YET_RELEASED", "CANCELLED", "HIATUS"]
USERNAME = re.compile(r"^[A-Za-z0-9_.]{3,30}$")

CACHE_TTL = {
    "/api/home": 30,
    "/api/manga": 30,
    "/api/manga/{manga_id}": 60,
    "/api/manga/{manga_id}/chapters": 60,
    "/api/chapters/{chapter_id}": 300,
    "/api/genres": 300,
}


class RegisterIn(BaseModel):
    username: str = Field(min_length=3, max_length=30)
    password: str = Field(min_length=8, max_length=128)


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=30)
    password: str = Field(min_length=1, max_length=128)


class ProgressIn(BaseModel):
    chapter_id: int = Field(ge=1, le=2_147_483_647)
    page: int = Field(ge=1, le=500)


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def card(row: dict) -> dict:
    row = dict(row)
    row["cover"] = pages.cover_url(row.get("cover"))
    row["genres"] = [g for g in (row.get("genres") or "").split(",") if g]
    return row


def make_router(fw, cache: bool = False, invalidate=None):
    """fw is the fastapi or the veloapi module. cache=True (veloapi) declares CACHE_TTL routes
    with `cache=`; invalidate(path=... | prefix=...) runs after writes that change cached answers."""
    APIRouter, Depends, Header, HTTPException, Query = fw.APIRouter, fw.Depends, fw.Header, fw.HTTPException, fw.Query

    def ID():
        return fw.Path(ge=1, le=2_147_483_647)

    api = APIRouter(prefix="/api")

    def C(path: str) -> dict:
        return {"cache": CACHE_TTL["/api" + path]} if cache else {}

    async def optional_user(authorization: str | None = Header(None)) -> dict | None:
        return auth.bearer(authorization)

    async def current_user(user: dict | None = Depends(optional_user)) -> dict:
        if user is None:
            raise HTTPException(401, "Not logged in", headers={"WWW-Authenticate": "Bearer"})
        return user

    async def manga_or_404(manga_id: int = ID()) -> int:
        if await DB.fetchval(Q.MANGA_EXISTS, manga_id) is None:
            raise HTTPException(404, "Manga not found")
        return manga_id

    @api.get("/health", tags=["meta"])
    async def health() -> dict:
        return {"ok": True, "db": DB.kind}

    # -- browsing (public, cacheable) ------------------------------------------------------
    @api.get("/home", tags=["browse"], **C("/home"))
    async def home() -> dict:
        popular, top, updated = await asyncio.gather(DB.fetch(Q.HOME_POPULAR), DB.fetch(Q.HOME_TOP), DB.fetch(Q.HOME_UPDATED))
        return {"popular": [card(r) for r in popular], "top": [card(r) for r in top], "updated": [card(r) for r in updated]}

    @api.get("/manga", tags=["browse"], **C("/manga"))
    async def search(q: str | None = Query(None, max_length=100), genre: str | None = Query(None, max_length=40),
                     status: Status | None = None, sort: Sort = "popularity",
                     page: int = Query(1, ge=1, le=10_000), per_page: int = Query(24, ge=1, le=60)) -> dict:
        text = q.strip().lower() or None if q else None
        args = (text, genre, status)
        rows, total = await asyncio.gather(DB.fetch(Q.list_sql(sort), *args, per_page, (page - 1) * per_page),
                                           DB.fetchval(Q.COUNT_SQL, *args))
        return {"items": [card(r) for r in rows], "total": total, "page": page, "per_page": per_page}

    @api.get("/genres", tags=["browse"], **C("/genres"))
    async def genres() -> list:
        return await DB.fetch(Q.GENRES)

    @api.get("/manga/{manga_id}", tags=["browse"], **C("/manga/{manga_id}"))
    async def manga_detail(manga_id: int = ID()) -> dict:
        row = await DB.fetchrow(Q.MANGA, manga_id)
        if row is None:
            raise HTTPException(404, "Manga not found")
        row = card(row)
        row["banner"] = pages.cover_url(row.get("banner"), "banners")
        row["first_chapter_id"] = await DB.fetchval(Q.FIRST_CHAPTER, manga_id)
        return row

    @api.get("/manga/{manga_id}/chapters", tags=["browse"], **C("/manga/{manga_id}/chapters"))
    async def chapters(manga_id: int = Depends(manga_or_404)) -> list:
        return await DB.fetch(Q.CHAPTERS, manga_id)

    @api.get("/chapters/{chapter_id}", tags=["reader"], **C("/chapters/{chapter_id}"))
    async def chapter(chapter_id: int = ID()) -> dict:
        """One chapter with the URL of every page (the reader loads them in order)."""
        c = await DB.fetchrow(Q.CHAPTER, chapter_id)
        if c is None:
            raise HTTPException(404, "Chapter not found")
        c["page_urls"] = [pages.page_url(c["manga_id"], c["number"], k) for k in range(1, c["pages"] + 1)]
        c["page_width"], c["page_height"] = 1080, 1560
        return c

    # -- accounts ----------------------------------------------------------------------------
    @api.post("/auth/register", status_code=201, tags=["auth"])
    async def register(body: RegisterIn) -> dict:
        if not USERNAME.match(body.username):
            raise HTTPException(422, "username may use letters, digits, '_' and '.' only")
        password_hash = await asyncio.to_thread(auth.hash_password, body.password)
        try:
            uid = await DB.fetchval(Q.INSERT_USER, body.username, password_hash, now())
        except Exception as e:
            if "unique" in str(e).lower() or "23505" in str(e):
                raise HTTPException(409, "username is already taken") from None
            raise
        return {"access_token": auth.make_token(uid, body.username), "token_type": "bearer",
                "user": {"id": uid, "username": body.username}}

    @api.post("/auth/login", tags=["auth"])
    async def login(body: LoginIn) -> dict:
        wait = auth.LOGIN_LIMIT.blocked(body.username)
        if wait:
            raise HTTPException(429, "Too many failed logins for this account; try again later",
                                headers={"retry-after": str(wait)})
        row = await DB.fetchrow(Q.USER_BY_NAME, body.username)
        stored = row.pop("password_hash") if row is not None else auth.DUMMY_HASH
        if not await asyncio.to_thread(auth.verify_password, body.password, stored) or row is None:
            auth.LOGIN_LIMIT.failed(body.username)
            raise HTTPException(401, "Wrong username or password")
        auth.LOGIN_LIMIT.succeeded(body.username)
        if auth.needs_rehash(stored):
            await DB.execute(Q.UPDATE_HASH, row["id"], await asyncio.to_thread(auth.hash_password, body.password))
        return {"access_token": auth.make_token(row["id"], row["username"]), "token_type": "bearer", "user": row}

    # -- the reader's own lists (never cached: per user) -----------------------------------
    @api.get("/me/bookmarks", tags=["me"])
    async def my_bookmarks(user: dict = Depends(current_user)) -> list:
        return [card(r) for r in await DB.fetch(Q.BOOKMARKS, user["id"])]

    @api.put("/me/bookmarks/{manga_id}", tags=["me"])
    async def add_bookmark(manga_id: int = Depends(manga_or_404), user: dict = Depends(current_user)) -> dict:
        await DB.execute(Q.ADD_BOOKMARK, user["id"], manga_id, now())
        return {"bookmarked": True}

    @api.delete("/me/bookmarks/{manga_id}", tags=["me"])
    async def delete_bookmark(manga_id: int = ID(), user: dict = Depends(current_user)) -> dict:
        await DB.execute(Q.DEL_BOOKMARK, user["id"], manga_id)
        return {"bookmarked": False}

    @api.get("/me/manga/{manga_id}", tags=["me"])
    async def my_state(manga_id: int = ID(), user: dict = Depends(current_user)) -> dict:
        """Bookmarked? Where did I stop? (for the detail page's buttons)"""
        mark, prog = await asyncio.gather(DB.fetchval(Q.IS_BOOKMARKED, user["id"], manga_id),
                                          DB.fetchrow(Q.PROGRESS_FOR, user["id"], manga_id))
        return {"bookmarked": mark is not None, "progress": prog}

    @api.post("/me/progress", tags=["me"])
    async def save_progress(body: ProgressIn, user: dict = Depends(current_user)) -> dict:
        c = await DB.fetchrow("SELECT manga_id, pages FROM chapters WHERE id = $1", body.chapter_id)
        if c is None:
            raise HTTPException(404, "Chapter not found")
        await DB.execute(Q.SAVE_PROGRESS, user["id"], c["manga_id"], body.chapter_id, min(body.page, c["pages"]), now())
        return {"saved": True}

    @api.get("/me/history", tags=["me"])
    async def history(user: dict = Depends(current_user)) -> list:
        return [card(r) for r in await DB.fetch(Q.HISTORY, user["id"])]

    return api
