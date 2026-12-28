"""A small, ordinary FastAPI app (written the FastAPI way first, then ported by changing imports only)."""
import sqlite3
import tempfile
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from pathlib import Path as FsPath
from typing import Annotated

from salama import (APIRouter, BackgroundTasks, Body, Cookie, Depends, Salama, Header, HTTPException, Path, Query,
                     Request, Response, status)
from salama.exceptions import RequestValidationError
from salama.middleware.cors import CORSMiddleware
from salama.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator

DB = FsPath(tempfile.gettempdir()) / f"todo-{uuid.uuid4().hex}.db"
LOG: list[str] = []


@asynccontextmanager
async def lifespan(app):
    con = sqlite3.connect(DB)
    con.execute("CREATE TABLE IF NOT EXISTS todo(id INTEGER PRIMARY KEY, title TEXT, priority TEXT, done INT)")
    con.commit()
    con.close()
    yield


app = Salama(title="Todo", description="A small todo API", version="1.2.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:3000"], allow_methods=["*"], allow_headers=["*"])


class Priority(str, Enum):
    low = "low"
    high = "high"


class TodoIn(BaseModel):
    title: str = Field(min_length=1, max_length=80, examples=["Buy milk"])
    priority: Priority = Priority.low
    note: str | None = None

    @field_validator("title")
    @classmethod
    def not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("title must not be blank")
        return v.strip()


class TodoOut(BaseModel):
    id: int
    title: str
    priority: Priority
    done: bool

    @computed_field
    @property
    def label(self) -> str:
        return f"#{self.id} {self.title}"


class NotFound(Exception):
    def __init__(self, what: str):
        self.what = what


@app.exception_handler(NotFound)
async def on_not_found(request: Request, exc: NotFound):
    return JSONResponse(status_code=404, content={"error": f"{exc.what} not found"})


@app.middleware("http")
async def add_header(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-App"] = "todo"
    return response


def get_db():
    con = sqlite3.connect(DB, check_same_thread=False)
    try:
        yield con
    finally:
        con.close()


def require_key(x_api_key: Annotated[str | None, Header()] = None):
    if x_api_key != "secret":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="bad key")


class Page:
    def __init__(self, skip: int = 0, limit: int = Query(10, ge=1, le=50)):
        self.skip, self.limit = skip, limit


Db = Annotated[sqlite3.Connection, Depends(get_db)]
todos = APIRouter(prefix="/todos", tags=["todos"], dependencies=[Depends(require_key)])


def row(r) -> TodoOut:
    return TodoOut(id=r[0], title=r[1], priority=r[2], done=bool(r[3]))


@todos.get("/", response_model=list[TodoOut], summary="List todos")
def list_todos(db: Db, page: Page = Depends(), q: str | None = Query(None, pattern="^[a-z ]+$", title="Search")):
    rows = db.execute("SELECT * FROM todo WHERE title LIKE ? ORDER BY id LIMIT ? OFFSET ?",
                      (f"%{q or ''}%", page.limit, page.skip)).fetchall()
    return [row(r) for r in rows]


@todos.post("/", status_code=status.HTTP_201_CREATED)
def add_todo(todo: TodoIn, db: Db, tasks: BackgroundTasks, response: Response) -> TodoOut:
    cur = db.execute("INSERT INTO todo(title, priority, done) VALUES (?, ?, 0)", (todo.title, todo.priority.value))
    db.commit()
    tasks.add_task(LOG.append, f"created {cur.lastrowid}")
    response.headers["Location"] = f"/todos/{cur.lastrowid}"
    return row((cur.lastrowid, todo.title, todo.priority, 0))


@todos.get("/{todo_id}")
def get_todo(todo_id: Annotated[int, Path(ge=1)], db: Db) -> TodoOut:
    r = db.execute("SELECT * FROM todo WHERE id = ?", (todo_id,)).fetchone()
    if r is None:
        raise NotFound(f"todo {todo_id}")
    return row(r)


@todos.delete("/{todo_id}", status_code=204)
def delete_todo(todo_id: int, db: Db):
    db.execute("DELETE FROM todo WHERE id = ?", (todo_id,))
    db.commit()


app.include_router(todos)


class UserIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    password: str
    age: int | None


class UserOut(BaseModel):
    name: str


class Node(BaseModel):
    name: str
    kids: list["Node"] = []


class Aliased(BaseModel):
    item_id: int = Field(alias="itemId")


@app.post("/users")
def make_user(user: UserIn) -> UserOut:
    return user  # type: ignore  (the annotation filters the password out, as in FastAPI)


@app.post("/tree")
def tree(node: Node):
    return {"n": len(node.kids)}


@app.post("/aliased")
def aliased(a: Aliased):
    return a


@app.post("/raw")
def raw(data: dict):
    return {"keys": sorted(data)}


@app.post("/same-key")
def same_key(a: dict = Body(alias="k"), b: dict = Body(alias="k"), n: int = Body(1)):
    return [a, b, n]


@app.post("/same-key-async")
async def same_key_async(a: list[int] = Body(alias="k"), b: list[int] = Body(alias="k")):
    return [a, b]


@app.post("/embed")
def embed(name: str = Body(embed=True), n: int = Body(1)):
    return {"name": name, "n": n}


@app.post("/optional")
def optional(todo: TodoIn | None = None):
    return {"got": todo is not None}


@app.get("/uuid/{key}")
def by_uuid(key: uuid.UUID, amount: Decimal = Decimal("1.5"), tag: Annotated[set[int], Query()] = set()):
    return {"key": key, "amount": amount, "tags": sorted(tag), "raw": tag}


@app.get("/files/{name:path}")
def files(name: str):
    return {"name": name}


@app.get("/page", response_class=HTMLResponse)
def page():
    return "<h1>hi</h1>"


@app.get("/old")
def old():
    return RedirectResponse("/page")


@app.get("/cookie")
def cookie(response: Response, seen: str | None = Cookie(None)):
    response.set_cookie("seen", "yes", httponly=True)
    response.set_cookie("other", "1")
    return {"seen": seen}


@app.get("/log")
def log():
    return LOG


@app.get("/alias")
def alias(item_query: str = Query("d", alias="item-query"), when: datetime | None = None):
    return {"q": item_query, "when": when, "now_ok": datetime.now(timezone.utc) is not None}


@app.exception_handler(RequestValidationError)
async def on_invalid(request: Request, exc: RequestValidationError):
    return JSONResponse(status_code=422, content={"detail": [{k: e[k] for k in ("type", "loc")} for e in exc.errors()]})
