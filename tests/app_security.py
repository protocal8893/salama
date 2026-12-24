"""Logins, written the FastAPI way. SALAMA_SECURITY_FASTAPI=1 runs the same app on FastAPI, to compare."""
import os
import threading
from typing import Annotated

if os.environ.get("SALAMA_SECURITY_FASTAPI"):
    from fastapi import APIRouter, FastAPI as App, Depends, HTTPException, Request, Security, WebSocket
    from fastapi.security import (
        APIKeyCookie, APIKeyHeader, APIKeyQuery, HTTPAuthorizationCredentials, HTTPBasic, HTTPBasicCredentials,
        HTTPBearer, HTTPDigest, OAuth2AuthorizationCodeBearer, OAuth2PasswordBearer, OAuth2PasswordRequestForm,
        OAuth2PasswordRequestFormStrict, OpenIdConnect, SecurityScopes)
    from fastapi.security.http import HTTPBase
    from fastapi.security.oauth2 import OAuth2
else:
    from salama import APIRouter, Salama as App, Depends, HTTPException, Request, Security, WebSocket
    from salama.security import (
        APIKeyCookie, APIKeyHeader, APIKeyQuery, HTTPAuthorizationCredentials, HTTPBase, HTTPBasic,
        HTTPBasicCredentials, HTTPBearer, HTTPDigest, OAuth2, OAuth2AuthorizationCodeBearer, OAuth2PasswordBearer,
        OAuth2PasswordRequestForm, OAuth2PasswordRequestFormStrict, OpenIdConnect, SecurityScopes)

app = App()
oauth2 = OAuth2PasswordBearer(tokenUrl="token", scopes={"me": "Read yourself", "items": "Read items"})
USERS = {"ann": ["me", "items"], "bob": ["me"]}


@app.post("/token")
def token(form: Annotated[OAuth2PasswordRequestForm, Depends()]):
    if form.username not in USERS or form.password != "secret":
        raise HTTPException(400, "Incorrect username or password")
    return {"access_token": form.username, "token_type": "bearer", "scopes": form.scopes, "client": form.client_id}


@app.post("/token/strict")
def token_strict(form: Annotated[OAuth2PasswordRequestFormStrict, Depends()]):
    return {"grant": form.grant_type}


@app.get("/plain")
def plain(token: Annotated[str, Depends(oauth2)]):
    return {"token": token}


def current_user(scopes: SecurityScopes, token: Annotated[str, Depends(oauth2)]) -> dict:
    if token not in USERS:
        raise HTTPException(401, "Bad token", headers={"WWW-Authenticate": f'Bearer scope="{scopes.scope_str}"'})
    for s in scopes.scopes:
        if s not in USERS[token]:
            raise HTTPException(403, f"needs {s}")
    return {"name": token, "asked": scopes.scopes}


def active_user(user: Annotated[dict, Security(current_user, scopes=["me"])]) -> dict:
    return user


@app.get("/me")
def me(user: Annotated[dict, Depends(active_user)]):
    return user


@app.get("/items")
async def items(user: Annotated[dict, Security(active_user, scopes=["items"])]):
    return user


@app.get("/two")
def two(a: Annotated[dict, Security(current_user, scopes=["me"])], b: Annotated[dict, Security(current_user, scopes=["items"])],
        c: Annotated[dict, Depends(current_user)]):
    return [a["asked"], b["asked"], c["asked"]]


CALLS = []


def counted(scopes: SecurityScopes) -> int:
    CALLS.append(scopes.scope_str)
    return len(CALLS)


@app.get("/once")
def once(a: Annotated[int, Security(counted, scopes=["x", "y"])], b: Annotated[int, Security(counted, scopes=["y", "x"])],
         c: Annotated[int, Security(counted, scopes=["z"])]):
    return [b - a, c - b]


bearer = HTTPBearer(bearerFormat="JWT", description="A token")
maybe = HTTPBearer(auto_error=False, scheme_name="Maybe")
basic = HTTPBasic()
Creds = Annotated[HTTPAuthorizationCredentials, Depends(bearer)]


@app.get("/bearer")
def bearer_(c: Creds):
    return {"scheme": c.scheme, "token": c.credentials}


@app.get("/maybe")
def maybe_(c: Annotated[HTTPAuthorizationCredentials | None, Depends(maybe)]):
    return c and c.credentials


@app.get("/basic")
def basic_(c: Annotated[HTTPBasicCredentials, Depends(basic)]):
    return [c.username, c.password]


@app.get("/basic/realm")
def basic_realm(c: Annotated[HTTPBasicCredentials | None, Depends(HTTPBasic(realm="shop", auto_error=False, scheme_name="Realm"))]):
    return c and c.username


@app.get("/digest")
def digest(c: Annotated[HTTPAuthorizationCredentials, Depends(HTTPDigest())]):
    return c.credentials


@app.get("/http")
def http(c: Annotated[HTTPAuthorizationCredentials, Depends(HTTPBase(scheme="token"))]):
    return [c.scheme, c.credentials]


@app.get("/key/query")
def key_query(k: Annotated[str, Security(APIKeyQuery(name="api_key"))]):
    return k


@app.get("/key/header")
def key_header(k: Annotated[str, Security(APIKeyHeader(name="X-API-Key"))]):
    return k


@app.get("/key/cookie")
def key_cookie(k: Annotated[str | None, Security(APIKeyCookie(name="session", auto_error=False))]):
    return k


@app.get("/oauth2")
def oauth2_(k: Annotated[str, Depends(OAuth2(flows={"password": {"tokenUrl": "token", "scopes": {}}}))]):
    return k


code = OAuth2AuthorizationCodeBearer("/fake/authorize", "/fake/token", scopes={"a": "A"})


@app.get("/code")
def code_(k: Annotated[str, Security(code, scopes=["a"])]):
    return k


@app.get("/openid")
def openid(k: Annotated[str, Depends(OpenIdConnect(openIdConnectUrl="/openid.json"))]):
    return k


class OnlyLong(HTTPBearer):  # a subclass, as people write for JWT
    async def __call__(self, request: Request):
        c = await super().__call__(request)
        if len(c.credentials) < 5:
            raise HTTPException(403, "short")
        return c.credentials


@app.get("/subclass")
async def subclass(token: Annotated[str, Depends(OnlyLong())]):
    return token


class Teapot(HTTPBearer):
    def make_not_authenticated_error(self):
        return HTTPException(418, "no tea")


@app.get("/own_error")
def own_error(c: Annotated[HTTPAuthorizationCredentials, Depends(Teapot())]):
    return c.credentials


router = APIRouter(prefix="/admin", dependencies=[Security(current_user, scopes=["items"])])


@router.get("/stats")
def stats():
    return "ok"


app.include_router(router)


@app.post("/named_request")
def named_request(request: dict, token: Annotated[str, Depends(oauth2)]):
    return [request, token]


@app.get("/thread")
def thread(token: Annotated[str, Depends(oauth2)]):
    return threading.current_thread() is not threading.main_thread()


@app.websocket("/ws")
async def ws(ws: WebSocket, key: Annotated[str, Security(APIKeyQuery(name="key", scheme_name="ws"))]):
    await ws.accept()
    await ws.send_text(key)
    await ws.close()


if __name__ == "__main__":
    import sys
    app.run("127.0.0.1", int(sys.argv[1]), workers=1)
