# Logins and API keys

[ภาษาไทย](security.th.md)

The same classes as `fastapi.security`: change the import to `salama.security`. They take the
credentials out of the request, answer `401` when there are none, and put an **Authorize** button in
`/docs`. Checking the credentials is your code.

## A login with user name and password

```python
import hashlib, hmac, os, secrets, time
from typing import Annotated
from salama import Depends, HTTPException, Salama
from salama.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm

app = Salama()
oauth2 = OAuth2PasswordBearer(tokenUrl="login")      # the route below; /docs signs in there

def hash_password(password: str, salt: bytes | None = None) -> bytes:
    salt = salt or os.urandom(16)
    return salt + hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)

USERS = {"ann": hash_password("secret")}             # in a real app: a database table
NOBODY = hash_password("")
SESSIONS: dict[str, tuple[str, float]] = {}          # the same: token -> (user, valid until)

@app.post("/login")
def login(form: Annotated[OAuth2PasswordRequestForm, Depends()]):
    stored = USERS.get(form.username, NOBODY)        # as slow for an unknown name as for a wrong password
    right = hmac.compare_digest(stored, hash_password(form.password, stored[:16]))
    if not right or form.username not in USERS:
        raise HTTPException(400, "Incorrect username or password")
    token = secrets.token_urlsafe(32)
    SESSIONS[token] = (form.username, time.time() + 24 * 3600)
    return {"access_token": token, "token_type": "bearer"}

def current_user(token: Annotated[str, Depends(oauth2)]) -> str:
    user, until = SESSIONS.get(token, ("", 0))
    if until < time.time():
        raise HTTPException(401, "Please sign in again", headers={"WWW-Authenticate": "Bearer"})
    return user

@app.get("/me")
def me(user: Annotated[str, Depends(current_user)]):
    return {"name": user}
```

- `SESSIONS` in memory is lost at a restart and is not shared by `workers=`: keep it in a database.
- Tokens that need no table (JWT) work as in the FastAPI tutorial: make and check them in the same two
  functions with a library such as PyJWT.
- Use HTTPS (a proxy such as Caddy or nginx in front): passwords and tokens are readable without it.
- The login form is parsed in Rust; `python-multipart` is not needed.

## Protect many routes

```python
from salama import APIRouter

admin = APIRouter(prefix="/admin", dependencies=[Depends(current_user)])

@admin.get("/stats")
def stats():
    return {"users": len(USERS)}

app.include_router(admin)
```

`Salama(dependencies=[...])` protects every route.

## Other ways to sign in

| Class | Reads | Gives |
|---|---|---|
| `OAuth2PasswordBearer(tokenUrl=)` | `Authorization: Bearer ...` | the token (`str`) |
| `OAuth2AuthorizationCodeBearer(authorizationUrl=, tokenUrl=)` | the same, token from another login server | the token (`str`) |
| `HTTPBearer()` | `Authorization: Bearer ...` | `.scheme`, `.credentials` |
| `HTTPBasic(realm=)` | `Authorization: Basic ...` (the browser asks) | `.username`, `.password` |
| `APIKeyHeader(name=)`, `APIKeyQuery(name=)`, `APIKeyCookie(name=)` | a header, query parameter or cookie | the key (`str`) |
| `OpenIdConnect(openIdConnectUrl=)`, `OAuth2(flows=)` | `Authorization` | the whole header |
| `HTTPDigest()` | `Authorization: Digest ...` | `.scheme`, `.credentials` (the calculation is yours) |

```python
from salama.security import APIKeyHeader

api_key = APIKeyHeader(name="X-API-Key")
KEY = os.environ.get("API_KEY") or secrets.token_urlsafe()

@app.get("/report")
def report(key: Annotated[str, Depends(api_key)]):
    if not hmac.compare_digest(key.encode(), KEY.encode()):     # not ==, which leaks how much was right
        raise HTTPException(401, "Wrong key")
    return {"ok": True}
```

`auto_error=False` gives `None` instead of a `401`: for routes that also work signed out, or to accept
one of several ways.

## Scopes

`Security(function, scopes=[...])` is a `Depends` that names what a route needs. The function gets
the scopes in a `SecurityScopes` parameter and compares them with what the user may do:

```python
from salama import Security, SecurityScopes

RIGHTS = {"ann": {"items:read"}}

def allowed(needed: SecurityScopes, user: Annotated[str, Depends(current_user)]) -> str:
    if missing := set(needed.scopes) - RIGHTS.get(user, set()):
        raise HTTPException(403, f"You may not: {', '.join(sorted(missing))}")
    return user

@app.get("/items")
def items(user: Annotated[str, Security(allowed, scopes=["items:read"])]):
    return [f"{user}'s item"]

@app.delete("/items")
def delete_items(user: Annotated[str, Security(allowed, scopes=["items:delete"])]):
    return "deleted"
```

## Good to know

- These run in Python, before the handler. In a `def` route they run on the same thread, so signing in
  does not make a route `async`.
- A route with `cache=` cannot use them (an error at startup): the cache is shared by all users.
- `HTTPBasicCredentials` and `HTTPAuthorizationCredentials` are dataclasses here, not pydantic models.
- Basic passwords are read as UTF-8, so Thai passwords work (FastAPI refuses them).
- In a WebSocket route a refused client gets the `401` instead of a connection. Browsers cannot send an
  `Authorization` header with a WebSocket: use a cookie or `APIKeyQuery`.

## Testing

```python
from salama.testclient import TestClient   # needs httpx

client = TestClient(app)
token = client.post("/login", data={"username": "ann", "password": "secret"}).json()["access_token"]
client.get("/me", headers={"Authorization": f"Bearer {token}"})
```

Or skip the login with `app.dependency_overrides[current_user] = lambda: "ann"`.
