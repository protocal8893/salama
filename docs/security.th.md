# การล็อกอินและ API key

[English](security.md)

ใช้ class ชุดเดียวกับ `fastapi.security` แค่เปลี่ยน import เป็น `salama.security` ตัว class จะอ่านข้อมูลล็อกอินจาก request
ตอบ `401` ให้ถ้าไม่ได้ส่งมา และเพิ่มปุ่ม **Authorize** ในหน้า `/docs` ส่วนการตรวจว่าถูกต้องหรือไม่เป็นโค้ดของคุณ

## ล็อกอินด้วยชื่อผู้ใช้และรหัสผ่าน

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

- `SESSIONS` ใน RAM จะหายเมื่อเริ่มแอปใหม่ และไม่ได้ใช้ร่วมกันระหว่าง `workers=` แอปจริงให้เก็บในฐานข้อมูล
- ถ้าอยากใช้ token แบบไม่ต้องมีตาราง (JWT) ทำได้เหมือนในคู่มือ FastAPI คือสร้างและตรวจในสองฟังก์ชันเดิมนี้ด้วยไลบรารีอย่าง PyJWT
- ต้องใช้ HTTPS (วาง proxy เช่น Caddy หรือ nginx ไว้ข้างหน้า) ไม่อย่างนั้นคนอื่นอ่านรหัสผ่านและ token ระหว่างทางได้
- ฟอร์มล็อกอินอ่านใน Rust ไม่ต้องใช้ `python-multipart`

## ป้องกันหลาย route พร้อมกัน

```python
from salama import APIRouter

admin = APIRouter(prefix="/admin", dependencies=[Depends(current_user)])

@admin.get("/stats")
def stats():
    return {"users": len(USERS)}

app.include_router(admin)
```

ถ้าจะป้องกันทุก route ใช้ `Salama(dependencies=[...])`

## วิธีล็อกอินแบบอื่น

| Class | อ่านจาก | ได้ค่า |
|---|---|---|
| `OAuth2PasswordBearer(tokenUrl=)` | `Authorization: Bearer ...` | token (`str`) |
| `OAuth2AuthorizationCodeBearer(authorizationUrl=, tokenUrl=)` | เหมือนกัน แต่ token มาจากเซิร์ฟเวอร์ล็อกอินอื่น | token (`str`) |
| `HTTPBearer()` | `Authorization: Bearer ...` | `.scheme`, `.credentials` |
| `HTTPBasic(realm=)` | `Authorization: Basic ...` (browser ถามให้เอง) | `.username`, `.password` |
| `APIKeyHeader(name=)`, `APIKeyQuery(name=)`, `APIKeyCookie(name=)` | header, query parameter หรือ cookie | key (`str`) |
| `OpenIdConnect(openIdConnectUrl=)`, `OAuth2(flows=)` | `Authorization` | header ทั้งบรรทัด |
| `HTTPDigest()` | `Authorization: Digest ...` | `.scheme`, `.credentials` (ต้องคำนวณตรวจเอง) |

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

ใส่ `auto_error=False` แล้วจะได้ `None` แทนการตอบ `401` เหมาะกับ route ที่ไม่ล็อกอินก็ใช้ได้ หรือรับได้หลายวิธี

## Scopes (สิทธิ์)

`Security(ฟังก์ชัน, scopes=[...])` คือ `Depends` ที่บอกด้วยว่า route นี้ต้องมีสิทธิ์อะไร ฟังก์ชันจะได้รายการสิทธิ์ผ่านพารามิเตอร์ชนิด
`SecurityScopes` แล้วเทียบกับสิทธิ์ของผู้ใช้เอง:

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

## ควรรู้

- ส่วนนี้ทำงานใน Python ก่อนเข้า handler ถ้า route เป็น `def` จะทำงานบน thread เดิม การล็อกอินจึงไม่ทำให้ route กลายเป็น `async`
- route ที่ใส่ `cache=` ใช้ด้วยกันไม่ได้ (แจ้ง error ตอนเริ่มแอป) เพราะ cache ใช้ร่วมกันทุกคน
- `HTTPBasicCredentials` กับ `HTTPAuthorizationCredentials` ที่นี่เป็น dataclass ไม่ใช่ pydantic model
- รหัสผ่านแบบ Basic อ่านเป็น UTF-8 จึงใช้ภาษาไทยได้ (FastAPI ไม่รับ)
- ใน WebSocket คนที่ไม่ผ่านจะได้ `401` แทนการเชื่อมต่อ และ browser ส่ง header `Authorization` กับ WebSocket ไม่ได้
  ให้ใช้ cookie หรือ `APIKeyQuery`

## การทดสอบ

```python
from salama.testclient import TestClient   # needs httpx

client = TestClient(app)
token = client.post("/login", data={"username": "ann", "password": "secret"}).json()["access_token"]
client.get("/me", headers={"Authorization": f"Bearer {token}"})
```

หรือข้ามการล็อกอินด้วย `app.dependency_overrides[current_user] = lambda: "ann"`
