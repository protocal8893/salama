"""App exercising HTTPException, APIRouter, response_model, dates, Enum/Literal, constraints,
list query params, static files and gzip. Used by test_app.py.

python tests/app_phase1.py PORT
"""
import datetime
import enum
import sys
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from salama import APIRouter, Depends, HTTPException, Query, Salama

app = Salama(title="phase1")


@app.get("/required")
def required(q: str = Query(..., min_length=1)) -> dict:
    """Query(...) is a required parameter, as in FastAPI."""
    return {"q": q}
app.add_gzip(minimum_size=500)
app.mount_static("/", "static_site")


class Status(str, enum.Enum):
    airing = "airing"
    finished = "finished"


class Color(enum.Enum):
    red = 1
    blue = 2


class Review(BaseModel):
    rating: int = Field(ge=1, le=10)
    text: str = Field(min_length=3, max_length=50)
    watched_on: datetime.date
    posted_at: datetime.datetime | None = None
    status: Status = Status.airing
    tags: list[str] = Field(default=[], max_length=3)


class AnimeOut(BaseModel):
    id: int
    title: str
    status: Status
    aired: datetime.date


DB = {1: {"id": 1, "title": "A", "status": "airing", "aired": "2020-01-02", "secret": "hidden"}}

router = APIRouter(prefix="/api", tags=["anime"])


def get_anime(anime_id: int) -> dict:
    if anime_id not in DB:
        raise HTTPException(404, "Anime not found")
    return DB[anime_id]


@router.get("/anime/{anime_id}", response_model=AnimeOut)
def anime(a: dict = Depends(get_anime)):
    """One anime."""
    return a


@router.get("/anime-async/{anime_id}", response_model=AnimeOut)
async def anime_async(anime_id: int):
    if anime_id not in DB:
        raise HTTPException(404, "Anime not found", headers={"x-reason": "missing"})
    return DB[anime_id]


@router.get("/search")
def search(genre: Annotated[list[str], Query()] = [], sort: Literal["score", "popularity"] = "score",
           page: int = Query(1, ge=1), per_page: Annotated[int, Query(le=50)] = 20,
           color: Color | None = None, since: datetime.date | None = None) -> dict:
    return {"genre": genre, "sort": sort, "page": page, "per_page": per_page, "color": color, "since": since}


@router.post("/reviews", status_code=201)
def review(r: Review) -> dict:
    return {"rating": r.rating, "watched_on": r.watched_on, "status": r.status, "posted_at": r.posted_at,
            "types": [type(r.watched_on).__name__, type(r.status).__name__]}


@router.get("/big")
def big() -> dict:
    return {"items": ["x" * 20] * 100}


app.include_router(router)

if __name__ == "__main__":
    app.run("127.0.0.1", int(sys.argv[1]), threads=2)
