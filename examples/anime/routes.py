"""The anime API, written once in FastAPI style.

make_router(fastapi) and make_router(veloapi) build the same routes on either framework:
app_fastapi.py and app_velo.py only add start-up, static files and gzip.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import os
import re
import time
from typing import Literal

from pydantic import BaseModel, Field

import auth
import events
import queries as Q
from db import DB

Sort = Literal["popularity", "score", "title", "newest", "episodes"]
Status = Literal["FINISHED", "RELEASING", "NOT_YET_RELEASED", "CANCELLED", "HIATUS"]
AnimeType = Literal["TV", "TV_SHORT", "MOVIE", "SPECIAL", "OVA", "ONA", "MUSIC"]
ListStatus = Literal["watching", "plan_to_watch", "completed", "on_hold", "dropped"]
USERNAME = re.compile(r"^[A-Za-z0-9_.]{3,30}$")
DAYS = ["จันทร์", "อังคาร", "พุธ", "พฤหัสบดี", "ศุกร์", "เสาร์", "อาทิตย์"]


# ---- models -------------------------------------------------------------------------------------
class AnimeCard(BaseModel):
    id: int
    title: str
    title_english: str | None = None
    poster_url: str | None = None
    score: float | None = None
    year: int | None = None
    type: str | None = None
    status: str | None = None
    episodes_total: int | None = None
    genres: list[str] = []


class SearchPage(BaseModel):
    items: list[AnimeCard]
    total: int
    page: int
    per_page: int


class AnimeDetail(BaseModel):
    id: int
    title: str
    title_english: str | None
    title_japanese: str | None
    synopsis: str | None
    type: str | None
    status: str | None
    season: str | None
    year: int | None
    score: float | None
    popularity: int | None
    members: int | None
    episodes_total: int | None
    duration_min: int | None
    aired_from: dt.date | None
    poster_url: str | None
    trailer_youtube_id: str | None
    genres: list[str]
    studios: list[str]
    user_rating: float | None
    review_count: int
    episode_count: int
    first_episode_id: int | None
    my_list_status: str | None = None


class RegisterIn(BaseModel):
    username: str = Field(min_length=3, max_length=30)
    password: str = Field(min_length=8, max_length=128)
    display_name: str | None = Field(default=None, max_length=50)
    email: str | None = Field(default=None, max_length=120)


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=30)
    password: str = Field(min_length=1, max_length=128)


class ReviewIn(BaseModel):
    rating: int = Field(ge=1, le=10)
    text: str = Field(min_length=1, max_length=2000)


class CommentIn(BaseModel):
    text: str = Field(min_length=1, max_length=1000)
    parent_id: int | None = None


class EventIn(BaseModel):
    type: Literal["view", "click", "watch"]
    anime_id: int = Field(ge=1)
    episode_id: int | None = Field(default=None, ge=1)
    seconds: int = Field(default=0, ge=0, le=3600)


class EventBatch(BaseModel):
    events: list[EventIn] = Field(min_length=1, max_length=100)


class ProgressIn(BaseModel):
    episode_id: int
    position_sec: int = Field(ge=0, le=86_400)
    completed: bool = False


class WatchlistIn(BaseModel):
    status: ListStatus = "plan_to_watch"


# ---- helpers ------------------------------------------------------------------------------------
def card(row: dict) -> dict:
    row = dict(row)
    row["genres"] = [g for g in (row.pop("genres_text", "") or "").split(",") if g]
    row.pop("total", None)
    return row


def latest_per_anime(rows: list[dict], n: int) -> list[dict]:
    """Newest episode of each anime (rows are newest first)."""
    seen: set[int] = set()
    out = []
    for r in rows:
        if r["anime_id"] not in seen:
            seen.add(r["anime_id"])
            out.append(r)
            if len(out) == n:
                break
    return out


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


_count_cache: dict[tuple, tuple[float, int]] = {}


def page_args(page: int, per_page: int) -> tuple[int, int]:
    return per_page, (page - 1) * per_page


# Public read endpoints and how long their answers may be reused (seconds). Requests with an
# Authorization header are never answered from a cache (their answer can be personal).
CACHE_TTL = {
    "/api/stats": 60,
    "/api/home": 30,
    "/api/anime": 30,
    "/api/anime/{anime_id}": 60,
    "/api/anime/{anime_id}/episodes": 60,
    "/api/anime/{anime_id}/related": 300,
    "/api/anime/{anime_id}/reviews": 15,
    "/api/genres": 300,
    "/api/studios": 300,
    "/api/schedule": 300,
    "/api/trending/today": 30,
    "/api/episodes/{episode_id}": 60,
    "/api/episodes/{episode_id}/comments": 10,
    "/api/users/{username}": 30,
}


def make_router(fw, cache: bool = False, invalidate=None):
    """fw is the fastapi or the veloapi module.

    cache=True (veloapi): declare the CACHE_TTL routes with `cache=`. invalidate(path=... | prefix=...)
    is called after writes that change cached answers (with any response cache, veloapi's or not)."""
    APIRouter, Depends, Header, HTTPException, Query = fw.APIRouter, fw.Depends, fw.Header, fw.HTTPException, fw.Query
    def ID():  # ids are Postgres int4: larger ones get 422, not a database error
        return fw.Path(ge=1, le=2_147_483_647)  # a new marker per parameter (FastAPI keeps state in it)
    api = APIRouter(prefix="/api")

    # rows that go out unchanged are encoded to JSON in Rust (veloapi + ANIME_DRIVER=rust)
    raw = fw.__name__ == "veloapi" and hasattr(DB, "fetch_json")

    # Every page of an anime first checks that it exists, every progress save looks up the episode.
    # ANIME_BATCH=1: requests that arrive together share one such query. Off by default: fewer
    # queries, but no clear gain in requests/s here (loadtest/nplus1.py --site).
    batch = fw.__name__ == "veloapi" and hasattr(DB, "loader") and os.environ.get("ANIME_BATCH", "0") == "1"
    anime_loader = DB.loader(Q.ANIMES_EXIST) if batch else None
    duration_loader = DB.loader(Q.EPISODE_DURATIONS) if batch else None

    async def anime_exists(anime_id: int) -> bool:
        if anime_loader is not None:
            return await anime_loader.load(anime_id) is not None
        return await DB.fetchval(Q.ANIME_EXISTS, anime_id) is not None

    async def episode_duration(episode_id: int) -> int | None:
        if duration_loader is not None:
            row = await duration_loader.load(episode_id)
            return row["duration_sec"] if row else None
        return await DB.fetchval(Q.EPISODE_DURATION, episode_id)

    def C(path: str) -> dict:
        return {"cache": CACHE_TTL["/api" + path]} if cache else {}

    def drop(**kw) -> None:
        if invalidate is not None:
            invalidate(**kw)

    # -- auth dependencies (the token carries id and username: no database round trip) --
    async def optional_user(authorization: str | None = Header(None)) -> dict | None:
        return auth.bearer(authorization)

    async def current_user(user: dict | None = Depends(optional_user)) -> dict:
        if user is None:
            raise HTTPException(401, "Not logged in", headers={"WWW-Authenticate": "Bearer"})
        return user

    async def anime_or_404(anime_id: int = ID()) -> int:
        if not await anime_exists(anime_id):
            raise HTTPException(404, "Anime not found")
        return anime_id

    # -- events (views, clicks, watch time): buffered, written in batches by events.py -------
    anime_ids: set[int] = set()

    @api.post("/events", status_code=202, tags=["events"])
    async def post_events(batch: EventBatch, user: dict | None = Depends(optional_user)) -> dict:
        """Up to 100 events per request. Answers at once (202); they are written within about a
        second. 503 + Retry-After when the server is behind on writing."""
        if not anime_ids:
            anime_ids.update(r["id"] for r in await DB.fetch(Q.ANIME_IDS))
        known = [e for e in batch.events if e.anime_id in anime_ids]
        rows = events.parse([e.model_dump() for e in known], user["id"] if user else None)
        if rows and not events.SINK.add(rows):
            raise HTTPException(503, "Too many events right now, try again shortly", headers={"Retry-After": "2"})
        return {"accepted": len(rows), "ignored": len(batch.events) - len(rows)}

    @api.get("/trending/today", tags=["events"], **C("/trending/today"))
    async def trending_today(limit: int = Query(12, ge=1, le=50)) -> list:
        """Most viewed anime today (UTC), from the event counters."""
        day = dt.datetime.now(dt.timezone.utc).date()
        return [{**card(r), "views": r["views"], "watch_seconds": r["watch_seconds"]}
                for r in await DB.fetch(Q.TRENDING_TODAY, day, limit)]

    @api.get("/_events", tags=["meta"])
    def event_stats() -> dict:
        """This process's event counters (for the load test)."""
        return {**events.SINK.stats, "pending": events.SINK.pending()}

    # -- catalogue ---------------------------------------------------------------------------
    @api.get("/health", tags=["meta"])
    async def health() -> dict:
        return {"status": "ok", "db": DB.kind}

    @api.get("/stats", tags=["meta"], **C("/stats"))
    async def stats() -> dict:
        return await DB.fetchrow(Q.STATS)

    @api.get("/home", tags=["catalogue"], **C("/home"))
    async def home() -> dict:
        """Everything the home page shows, in one call."""
        # five independent queries: with Postgres they run at the same time on separate connections
        hero, trending, popular, top_rated, latest, today = await asyncio.gather(
            DB.fetch(Q.HOME_HERO), DB.fetch(Q.HOME_TRENDING), DB.fetch(Q.HOME_POPULAR),
            DB.fetch(Q.HOME_TOP_RATED), DB.fetch(Q.LATEST_EPISODES),
            DB.fetch(Q.TRENDING_TODAY, dt.datetime.now(dt.timezone.utc).date(), 12))
        return {
            "hero": [card(r) for r in hero],
            "today": [{**card(r), "views": r["views"]} for r in today],
            "trending": [card(r) for r in trending],
            "popular": [card(r) for r in popular],
            "top_rated": [card(r) for r in top_rated],
            "latest_episodes": latest_per_anime(latest, 12),
        }

    @api.get("/anime", response_model=SearchPage, tags=["catalogue"], **C("/anime"))
    async def search(q: str | None = Query(None, max_length=100), genre: list[str] = Query([]),
                     status: Status | None = None, type: AnimeType | None = None,
                     year: int | None = Query(None, ge=1900, le=2100), studio: str | None = None,
                     sort: Sort = "popularity", page: int = Query(1, ge=1, le=1000),
                     per_page: int = Query(24, ge=1, le=100)):
        """Browse and search: text, genres (all must match), status, type, year, studio, sort, pages."""
        sql, args, count_sql, count_args = Q.search(q.strip() if q else None, genre, status, type, year, studio, sort,
                                                    *page_args(page, per_page))
        rows = await DB.fetch(sql, *args)
        key = (count_sql, *count_args)
        hit = _count_cache.get(key)
        if hit is not None and hit[0] < time.monotonic():
            # expired: this request recounts; the others meanwhile keep the old total for up to
            # 10 s instead of all counting at once
            _count_cache[key] = (time.monotonic() + 10, hit[1])
            hit = None
        if hit is None:
            # counting every match is the slow part of a search: keep totals for a minute
            hit = (time.monotonic() + 60, await DB.fetchval(count_sql, *count_args))
            if len(_count_cache) > 5000:
                _count_cache.clear()
            _count_cache[key] = hit
        return {"items": [card(r) for r in rows], "total": hit[1], "page": page, "per_page": per_page}

    @api.get("/anime/{anime_id}", response_model=AnimeDetail, tags=["catalogue"], **C("/anime/{anime_id}"))
    async def anime_detail(anime_id: int = ID(), user: dict | None = Depends(optional_user)):
        row = await DB.fetchrow(Q.ANIME_DETAIL, anime_id)
        if row is None:
            raise HTTPException(404, "Anime not found")
        row["genres"] = [g for g in row.pop("genres_text").split(",") if g]
        row["studios"] = [s for s in row.pop("studios_text").split(",") if s]
        if row["user_rating"] is not None:
            row["user_rating"] = round(row["user_rating"], 2)
        if user:
            row["my_list_status"] = await DB.fetchval(Q.WATCHLIST_STATUS, user["id"], anime_id)
        return row

    @api.get("/anime/{anime_id}/episodes", tags=["catalogue"], **C("/anime/{anime_id}/episodes"))
    async def episodes(anime_id: int = Depends(anime_or_404), user: dict | None = Depends(optional_user)) -> list:
        rows = await DB.fetch(Q.EPISODES, anime_id)
        if user:
            seen = {r["episode_id"]: r for r in await DB.fetch(Q.EPISODES_PROGRESS, user["id"], anime_id)}
            for r in rows:
                h = seen.get(r["id"])
                r["progress_sec"] = h["progress_sec"] if h else 0
                r["completed"] = bool(h["completed"]) if h else False
        return rows

    @api.get("/anime/{anime_id}/related", tags=["catalogue"], **C("/anime/{anime_id}/related"))
    async def related(anime_id: int = Depends(anime_or_404)) -> list:
        return [card(r) for r in await DB.fetch(Q.RELATED, anime_id)]

    @api.get("/anime/{anime_id}/reviews", tags=["community"], **C("/anime/{anime_id}/reviews"))
    async def reviews(anime_id: int = Depends(anime_or_404), page: int = Query(1, ge=1, le=100_000),
                      per_page: int = Query(10, ge=1, le=50)) -> dict:
        rows = await DB.fetch(Q.REVIEWS, anime_id, *page_args(page, per_page))
        total = rows[0]["total"] if rows else 0
        for r in rows:
            del r["total"]
        return {"items": rows, "total": total, "page": page, "per_page": per_page}

    @api.post("/anime/{anime_id}/reviews", status_code=201, tags=["community"])
    async def post_review(review: ReviewIn, anime_id: int = Depends(anime_or_404),
                          user: dict = Depends(current_user)) -> dict:
        row = await DB.fetchrow(Q.INSERT_REVIEW, user["id"], anime_id, review.rating, review.text.strip(), now())
        drop(path=f"/api/anime/{anime_id}/reviews")
        drop(path=f"/api/anime/{anime_id}")
        drop(path=f"/api/users/{user['username']}")
        return {**row, "username": user["username"]}

    @api.get("/genres", tags=["catalogue"], **C("/genres"))
    async def genres() -> list:
        return await (DB.fetch_json if raw else DB.fetch)(Q.GENRES)

    @api.get("/studios", tags=["catalogue"], **C("/studios"))
    async def studios(limit: int = Query(50, ge=1, le=500)) -> list:
        return await (DB.fetch_json if raw else DB.fetch)(Q.STUDIOS, limit)

    @api.get("/schedule", tags=["catalogue"], **C("/schedule"))
    async def schedule() -> list:
        """Weekly simulcast schedule (simulated: weekday of each show's first air date)."""
        days: list[dict] = [{"day": i, "name": n, "anime": []} for i, n in enumerate(DAYS)]
        for r in await DB.fetch(Q.SCHEDULE):
            day = r.pop("airing_day")
            if day is not None:
                days[day]["anime"].append(card(r))
        return days

    # -- watching ----------------------------------------------------------------------------
    @api.get("/episodes/{episode_id}", tags=["watch"], **C("/episodes/{episode_id}"))
    async def episode(episode_id: int = ID(), user: dict | None = Depends(optional_user)) -> dict:
        row = await DB.fetchrow(Q.EPISODE, episode_id)
        if row is None:
            raise HTTPException(404, "Episode not found")
        n = row["number"]
        near = {r["number"]: r["id"] for r in await DB.fetch(Q.EPISODE_NEIGHBOURS, row["anime_id"], n - 1, n + 1)}
        row["prev_episode_id"] = near.get(n - 1)
        row["next_episode_id"] = near.get(n + 1)
        row["progress_sec"], row["completed"] = 0, False
        if user:
            h = await DB.fetchrow(Q.EPISODE_PROGRESS, user["id"], episode_id)
            if h:
                row["progress_sec"], row["completed"] = h["progress_sec"], bool(h["completed"])
        return row

    @api.get("/episodes/{episode_id}/comments", tags=["community"], **C("/episodes/{episode_id}/comments"))
    async def comments(episode_id: int = ID(), page: int = Query(1, ge=1, le=100_000), per_page: int = Query(20, ge=1, le=100)) -> dict:
        rows = await DB.fetch(Q.COMMENTS, episode_id, *page_args(page, per_page))
        total = rows[0]["total"] if rows else 0
        for r in rows:
            del r["total"]
        return {"items": rows, "total": total, "page": page, "per_page": per_page}

    @api.post("/episodes/{episode_id}/comments", status_code=201, tags=["community"])
    async def post_comment(comment: CommentIn, episode_id: int = ID(), user: dict = Depends(current_user)) -> dict:
        if await episode_duration(episode_id) is None:
            raise HTTPException(404, "Episode not found")
        if comment.parent_id is not None:
            parent = await DB.fetchrow(Q.COMMENT_EPISODE, comment.parent_id)
            if parent is None or parent["episode_id"] != episode_id:
                raise HTTPException(422, "parent_id is not a comment on this episode")
        row = await DB.fetchrow(Q.INSERT_COMMENT, episode_id, user["id"], comment.parent_id, comment.text.strip(), now())
        drop(path=f"/api/episodes/{episode_id}/comments")
        return {**row, "username": user["username"]}

    @api.delete("/comments/{comment_id}", tags=["community"])
    async def delete_comment(comment_id: int = ID(), user: dict = Depends(current_user)) -> dict:
        row = await DB.fetchrow(Q.COMMENT_EPISODE, comment_id)
        if row is None:
            raise HTTPException(404, "Comment not found")
        if row["user_id"] != user["id"]:
            raise HTTPException(403, "You can only delete your own comments")
        await DB.execute(Q.DELETE_COMMENT, comment_id)
        drop(path=f"/api/episodes/{row['episode_id']}/comments")
        return {"deleted": comment_id}

    # -- accounts ----------------------------------------------------------------------------
    @api.post("/auth/register", status_code=201, tags=["auth"])
    async def register(body: RegisterIn) -> dict:
        if not USERNAME.match(body.username):
            raise HTTPException(422, "username may use letters, digits, '_' and '.' only")
        email = body.email.strip().lower() if body.email else None
        if email is not None and "@" not in email:
            raise HTTPException(422, "email is not valid")
        if await DB.fetchval(Q.USER_EXISTS, body.username, email) is not None:
            raise HTTPException(409, "username or email is already taken")
        # PBKDF2 takes tens of ms: run it off the event loop so other requests keep flowing
        password_hash = await asyncio.to_thread(auth.hash_password, body.password)
        try:
            row = await DB.fetchrow(Q.INSERT_USER, body.username, body.display_name or body.username, email,
                                    password_hash, "th", now())
        except Exception as e:  # two registrations of one name at once: the UNIQUE constraint decides
            if "unique" in str(e).lower() or "23505" in str(e):
                raise HTTPException(409, "username or email is already taken") from None
            raise
        drop(path="/api/stats")
        return {"access_token": auth.make_token(row["id"], row["username"]), "token_type": "bearer", "user": row}

    @api.post("/auth/login", tags=["auth"])
    async def login(body: LoginIn) -> dict:
        wait = auth.LOGIN_LIMIT.blocked(body.username)
        if wait:
            raise HTTPException(429, "Too many failed logins for this account; try again later",
                                headers={"retry-after": str(wait)})
        row = await DB.fetchrow(Q.USER_BY_NAME, body.username)
        # unknown names cost the same hashing time, so timing does not tell which accounts exist
        stored = row.pop("password_hash") if row is not None else auth.DUMMY_HASH
        if not await asyncio.to_thread(auth.verify_password, body.password, stored) or row is None:
            auth.LOGIN_LIMIT.failed(body.username)
            raise HTTPException(401, "Wrong username or password")
        auth.LOGIN_LIMIT.succeeded(body.username)
        if auth.needs_rehash(stored):  # an old PBKDF2 hash (or an older scrypt cost): upgrade it
            await DB.execute(Q.SET_PASSWORD_HASH, await asyncio.to_thread(auth.hash_password, body.password), row["id"])
        return {"access_token": auth.make_token(row["id"], row["username"]), "token_type": "bearer", "user": row}

    @api.get("/users/{username}", tags=["community"], **C("/users/{username}"))
    async def profile(username: str) -> dict:
        row = await DB.fetchrow(Q.PROFILE, username)
        if row is None:
            raise HTTPException(404, "User not found")
        row["recent_reviews"] = await DB.fetch(Q.PROFILE_REVIEWS, row["id"])
        return row

    @api.get("/me", tags=["me"])
    async def me(user: dict = Depends(current_user)) -> dict:
        if raw:
            row = await DB.fetchrow_json(Q.ME, user["id"])
            if bytes(row) != b"null":
                return row
            raise HTTPException(401, "User no longer exists")
        row = await DB.fetchrow(Q.ME, user["id"])
        if row is None:
            raise HTTPException(401, "User no longer exists")
        return row

    @api.get("/me/watchlist", tags=["me"])
    async def my_watchlist(user: dict = Depends(current_user)) -> list:
        out = []
        for r in await DB.fetch(Q.WATCHLIST, user["id"]):
            status, added = r.pop("list_status"), r.pop("added_at")
            out.append({**card(r), "list_status": status, "added_at": added})
        return out

    @api.put("/me/watchlist/{anime_id}", tags=["me"])
    async def put_watchlist(body: WatchlistIn, anime_id: int = Depends(anime_or_404),
                            user: dict = Depends(current_user)) -> dict:
        await DB.execute(Q.UPSERT_WATCHLIST, user["id"], anime_id, body.status, now())
        return {"anime_id": anime_id, "status": body.status}

    @api.delete("/me/watchlist/{anime_id}", tags=["me"])
    async def delete_watchlist(anime_id: int = ID(), user: dict = Depends(current_user)) -> dict:
        await DB.execute(Q.DELETE_WATCHLIST, user["id"], anime_id)
        return {"anime_id": anime_id, "status": None}

    @api.get("/me/history", tags=["me"])
    async def my_history(user: dict = Depends(current_user), page: int = Query(1, ge=1, le=100_000),
                         per_page: int = Query(20, ge=1, le=100)) -> dict:
        rows = await DB.fetch(Q.HISTORY, user["id"], *page_args(page, per_page))
        total = rows[0]["total"] if rows else 0
        for r in rows:
            del r["total"]
            r["completed"] = bool(r["completed"])
        return {"items": rows, "total": total, "page": page, "per_page": per_page}

    @api.get("/me/continue-watching", tags=["me"])
    async def continue_watching(user: dict = Depends(current_user)) -> list:
        return await (DB.fetch_json if raw else DB.fetch)(Q.CONTINUE_WATCHING, user["id"])

    @api.post("/me/progress", tags=["me"])
    async def save_progress(body: ProgressIn, user: dict = Depends(current_user)) -> dict:
        duration = await episode_duration(body.episode_id)
        if duration is None:
            raise HTTPException(404, "Episode not found")
        done = body.completed or body.position_sec >= duration * 0.9
        await DB.execute(Q.UPSERT_PROGRESS, user["id"], body.episode_id, min(body.position_sec, duration), done, now())
        return {"episode_id": body.episode_id, "progress_sec": min(body.position_sec, duration), "completed": done}

    return api
