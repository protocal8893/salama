from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, FastAPI, Form, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.security import OAuth2PasswordRequestForm
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload
from starlette.background import BackgroundTask

from . import models, schemas
from .database import Base, SessionLocal, engine
from .security import DB, CurrentUser, create_access_token, hash_password

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates", context_processors=[lambda request: {"site": "My blog"}])
templates.env.filters["shout"] = lambda s: s.upper() + "!"
log: list[str] = []


@asynccontextmanager
async def lifespan(app: FastAPI):
    Base.metadata.create_all(bind=engine)
    yield
    engine.dispose()


app = FastAPI(title="Blog", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
api = APIRouter(prefix="/api", tags=["api"])


@app.exception_handler(IntegrityError)
async def conflict(request: Request, exc: IntegrityError):
    return templates.TemplateResponse(request, "post.html", {"post": models.Post(title="Conflict", body="", created=__import__("datetime").datetime(2026, 1, 1))}, status_code=409)


@app.post("/token")
async def login(form: Annotated[OAuth2PasswordRequestForm, Depends()], db: DB) -> schemas.Token:
    user = db.scalar(select(models.User).filter_by(username=form.username))
    if user is None or user.hashed_password != hash_password(form.password):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Incorrect username or password", headers={"WWW-Authenticate": "Bearer"})
    return schemas.Token(access_token=create_access_token({"sub": user.username}), token_type="bearer")


@api.post("/users", response_model=schemas.UserOut, status_code=201)
def create_user(user: schemas.UserIn, db: DB):
    row = models.User(username=user.username, hashed_password=hash_password(user.password))
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


@api.get("/users", response_model=list[schemas.UserOut])
def users(db: DB, skip: int = 0, limit: int = 10):
    return db.scalars(select(models.User).offset(skip).limit(limit)).all()


@api.get("/me", response_model=schemas.UserOut)
async def me(user: CurrentUser):
    return user


@api.post("/posts", status_code=201)
def create_post(post: schemas.PostIn, user: CurrentUser, db: DB, tasks: BackgroundTasks) -> schemas.PostOut:
    row = models.Post(**post.model_dump(), owner_id=user.id)
    db.add(row)
    db.commit()
    db.refresh(row)
    tasks.add_task(log.append, f"new {row.id}")
    return row


@api.get("/posts", response_model=schemas.Page)
def list_posts(db: DB, q: str | None = None, limit: Annotated[int, Query(le=50)] = 10, offset: int = 0):
    found = select(models.Post)
    if q:
        found = found.where(models.Post.title.contains(q))
    total = db.scalar(select(func.count()).select_from(found.subquery()))
    return {"total": total, "items": db.scalars(found.order_by(models.Post.id).limit(limit).offset(offset)).all()}


@api.get("/posts/{post_id}", response_model=schemas.PostOut)
def get_post(post_id: int, db: DB):
    if (post := db.get(models.Post, post_id)) is None:
        raise HTTPException(404, "Post not found")
    return post


@api.patch("/posts/{post_id}", response_model=schemas.PostOut)
def patch_post(post_id: int, change: schemas.PostPatch, user: CurrentUser, db: DB):
    post = get_post(post_id, db)
    if post.owner_id != user.id:
        raise HTTPException(403, "Not yours")
    for k, v in change.model_dump(exclude_unset=True).items():
        setattr(post, k, v)
    db.commit()
    return post


@api.delete("/posts/{post_id}", status_code=204)
def delete_post(post_id: int, user: CurrentUser, db: DB):
    db.delete(get_post(post_id, db))
    db.commit()


@api.get("/titles")
def titles(db: DB):
    return [dict(r) for r in db.execute(select(models.Post.id, models.Post.title)).mappings()]


@api.get("/rows")
def rows(db: DB):
    return db.scalars(select(models.Post).order_by(models.Post.id)).all()


@api.get("/lazy/{user_id}", response_model=schemas.UserOut, response_model_exclude={"is_active"})
async def lazy(user_id: int, db: DB, response: Response, tasks: BackgroundTasks):
    response.headers["x-lazy"] = "1"
    tasks.add_task(log.append, "lazy")
    return db.get(models.User, user_id)


@api.get("/background")
def background():
    return JSONResponse({"ok": True}, background=BackgroundTask(log.append, "background"))


@api.get("/background-stream")
def background_stream():
    return StreamingResponse(iter(["a", "b"]), media_type="text/plain", background=BackgroundTask(log.append, "stream"))


@api.get("/limits/{kind}")
def limits(kind: Literal["a", "b"], n: Annotated[float, Query(gt=0.5)] = 1, tag: Annotated[list[str], Query(max_length=1)] = []):
    return kind


@api.get("/log")
def read_log():
    return log


@app.get("/", response_class=HTMLResponse)
def index(request: Request, db: DB):
    posts = db.scalars(select(models.Post).options(selectinload(models.Post.owner)).order_by(models.Post.id)).all()
    page = templates.TemplateResponse(request=request, name="index.html", context={"posts": posts})
    page.set_cookie("seen", "1")
    return page


@app.get("/posts/{post_id}", response_class=HTMLResponse, name="post_page")
async def post_page(request: Request, post_id: int, db: DB):
    post = db.get(models.Post, post_id)
    if post is None:
        return templates.TemplateResponse(request, "post.html", {"post": {"title": "404", "body": "<none>", "created": __import__("datetime").date(2026, 1, 1)}}, 404, {"X-Missing": "1"})
    return templates.TemplateResponse(request, "post.html", {"post": post})


@app.post("/posts/{post_id}/edit")
def edit(request: Request, post_id: int, title: Annotated[str, Form()], db: DB):
    db.get(models.Post, post_id).title = title
    db.commit()
    return RedirectResponse(request.url_for("post_page", post_id=post_id), status_code=status.HTTP_303_SEE_OTHER)


@app.get("/shout")
def shout():
    return Response(templates.env.from_string("{{ 'hi'|shout }}").render(), media_type="text/plain")


app.include_router(api)
