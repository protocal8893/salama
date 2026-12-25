import hashlib
from datetime import datetime, timedelta, timezone
from typing import Annotated

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from jwt.exceptions import InvalidTokenError
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import models
from .database import get_db

SECRET_KEY = "only-for-this-test-0123456789abcdef"
ALGORITHM = "HS256"
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="token")
DB = Annotated[Session, Depends(get_db)]


def hash_password(p: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", p.encode(), b"salt", 1000).hex()


def create_access_token(data: dict, expires_delta: timedelta = timedelta(minutes=15)) -> str:
    return jwt.encode(data | {"exp": datetime.now(timezone.utc) + expires_delta}, SECRET_KEY, algorithm=ALGORITHM)


async def get_current_user(token: Annotated[str, Depends(oauth2_scheme)], db: DB) -> models.User:
    error = HTTPException(status.HTTP_401_UNAUTHORIZED, "Could not validate credentials", {"WWW-Authenticate": "Bearer"})
    try:
        username = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM]).get("sub")
    except InvalidTokenError:
        raise error
    user = db.scalar(select(models.User).where(models.User.username == username))
    if user is None:
        raise error
    return user


def get_active_user(user: Annotated[models.User, Depends(get_current_user)]) -> models.User:
    if not user.is_active:
        raise HTTPException(400, "Inactive user")
    return user


CurrentUser = Annotated[models.User, Depends(get_active_user)]
