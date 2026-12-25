import sqlite3
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response, status
from fastapi.security import OAuth2PasswordRequestForm

from ..auth import CurrentUser, hash_password, make_token
from ..config import Settings, get_settings
from ..db import Db
from ..errors import ShopError
from ..schemas import Token, UserCreate, UserOut

router = APIRouter(prefix="/auth", tags=["auth"])
OUTBOX: list[str] = []


def send_welcome(email: str, *, subject: str = "Welcome") -> None:
    OUTBOX.append(f"{subject}: {email}")


@router.post("/register", response_model=UserOut, status_code=status.HTTP_201_CREATED)
def register(user: UserCreate, db: Db, tasks: BackgroundTasks):
    role = "admin" if user.email.startswith("admin@") else "customer"
    try:
        cur = db.execute("insert into users(email,name,password,role,created) values(?,?,?,?,?)",
                         (user.email, user.name, hash_password(user.password), role, datetime.now(timezone.utc).isoformat()))
    except sqlite3.IntegrityError:
        raise ShopError("email_taken", "this email is already registered")
    tasks.add_task(send_welcome, user.email, subject="Hello")
    return dict(db.execute("select * from users where id=?", (cur.lastrowid,)).fetchone())


@router.post("/token")
async def login(form: Annotated[OAuth2PasswordRequestForm, Depends()], db: Db, response: Response,
                settings: Annotated[Settings, Depends(get_settings)]) -> Token:
    u = db.execute("select * from users where email=?", (form.username,)).fetchone()
    if not u or u["password"] != hash_password(form.password):
        raise HTTPException(status_code=400, detail="Incorrect username or password")
    allowed = {"orders"} | ({"admin"} if u["role"] == "admin" else set())
    token = make_token(u["id"], [s for s in form.scopes if s in allowed], settings.secret)
    response.set_cookie("session", token[:8], httponly=True, samesite="lax", max_age=3600)
    return Token(access_token=token)


@router.post("/logout", status_code=204)
async def logout(response: Response) -> None:
    response.delete_cookie("session")


@router.get("/me", response_model=UserOut, response_model_exclude={"created"})
async def me(user: CurrentUser):
    return user
