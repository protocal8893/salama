import base64
import hashlib
import hmac
import json
import time
from typing import Annotated

from fastapi import Depends, HTTPException, Security, status
from fastapi.security import OAuth2PasswordBearer, SecurityScopes

from .config import Settings, get_settings
from .db import Db

oauth2 = OAuth2PasswordBearer(tokenUrl="auth/token", scopes={"orders": "Place orders", "admin": "Manage the shop"})


def hash_password(p: str) -> str:
    return hashlib.sha256(p.encode()).hexdigest()


def make_token(user_id: int, scopes: list[str], secret: str, ttl: int = 3600) -> str:
    body = base64.urlsafe_b64encode(json.dumps({"sub": user_id, "scopes": scopes, "exp": time.time() + ttl}).encode()).decode()
    return body + "." + hmac.new(secret.encode(), body.encode(), "sha256").hexdigest()


def read_token(token: str, secret: str) -> dict | None:
    body, _, sig = token.partition(".")
    if not hmac.compare_digest(sig, hmac.new(secret.encode(), body.encode(), "sha256").hexdigest()):
        return None
    data = json.loads(base64.urlsafe_b64decode(body))
    return data if data["exp"] > time.time() else None


async def current_user(scopes: SecurityScopes, token: Annotated[str, Depends(oauth2)], db: Db,
                       settings: Annotated[Settings, Depends(get_settings)]):
    challenge = f'Bearer scope="{scopes.scope_str}"' if scopes.scopes else "Bearer"
    data = read_token(token, settings.secret)
    user = data and db.execute("select * from users where id=?", (data["sub"],)).fetchone()
    if not user:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid token", headers={"WWW-Authenticate": challenge})
    for s in scopes.scopes:
        if s not in data["scopes"]:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "not enough permissions", headers={"WWW-Authenticate": challenge})
    return dict(user)


CurrentUser = Annotated[dict, Depends(current_user)]
Buyer = Annotated[dict, Security(current_user, scopes=["orders"])]
Admin = Annotated[dict, Security(current_user, scopes=["admin"])]
