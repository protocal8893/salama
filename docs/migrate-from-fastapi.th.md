# ย้ายแอปจาก FastAPI

[English](migrate-from-fastapi.md)

โค้ด FastAPI ส่วนใหญ่รันได้เลยหลังเปลี่ยน import หน้านี้บอกว่าอะไรเหมือนเดิม อะไรต่าง และอะไรที่ยังไม่มี

## 1. เปลี่ยน import

```python
# เดิม
from fastapi import FastAPI, APIRouter, Depends, Header, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, HTMLResponse
app = FastAPI(title="Shop")

# ใหม่
from salama import Salama, APIRouter, Depends, Header, HTTPException, Path, Query, Request
from salama import JSONResponse, PlainTextResponse, HTMLResponse, Response
app = Salama(title="Shop")
```

รันด้วย `salama run main:app` แทน `uvicorn main:app`

## 2. สิ่งที่เหมือนเดิม

| FastAPI | salama |
|---|---|
| `@app.get / post / put / patch / delete` พร้อม `response_model=`, `status_code=`, `tags=` | เหมือนเดิม |
| `APIRouter(prefix=, tags=)` และ `app.include_router(router)` | เหมือนเดิม |
| `raise HTTPException(404, "Not found", headers=...)` ใน handler และ dependency | ได้ response เหมือนกัน |
| พารามิเตอร์ path, query, header จาก type hints, `Query()`, `Header()`, `Path()`, `Annotated[...]` | เหมือนเดิม |
| `Query(ge=1, le=100)`, `Field(ge=, gt=, le=, lt=, min_length=, max_length=)` | เหมือนเดิม ตรวจใน Rust |
| query แบบ `list[str]` (`?tag=a&tag=b`) ด้วย `Query()` | เหมือนเดิม |
| `datetime`, `date` (ISO 8601), `Enum`, `Literal[...]` | เหมือนเดิม ตรวจใน Rust |
| ใช้ Pydantic model (หรือ dataclass, TypedDict) เป็น JSON body | เหมือนเดิม |
| error `422` ที่มี `loc` / `msg` / `type` | รูปแบบเดียวกัน |
| handler แบบ `def` และ `async def` | เหมือนเดิม (ดูเรื่องเธรดด้านล่าง) |
| `Depends(...)` ซ้อนกันได้, แบบ `yield`, cache ต่อ request | เหมือนเดิม |
| `Request` (`method`, `path`, `headers`, `query_params`, `path_params`, `body`, `json()`) | ชื่อเดียวกัน |
| `Response`, `JSONResponse`, `PlainTextResponse`, `HTMLResponse` พร้อม `status_code` และ `headers` | เหมือนเดิม |
| `@app.middleware("http")` แบบ `(request, call_next)` | รูปแบบเดียวกัน |
| `/docs` และ `/openapi.json` | เหมือนเดิม |

## 3. สิ่งที่ต่าง

- **CORS:** ใช้ `app.add_cors(allow_origins=[...], allow_credentials=True)` แทน
  `app.add_middleware(CORSMiddleware, ...)` ทำงานใน Rust และแทบไม่มีต้นทุน
- **middleware ไม่ครอบ 404 และ 422** เพราะ Rust ตอบ path ที่ไม่มีและข้อมูลที่ผิดก่อนจะเรียก Python
  middleware จึงไม่เห็น response เหล่านี้ ถ้ามี route แบบ `async def` middleware ทุกตัวต้องเป็น `async def` ด้วย
  (salama จะบอกตอนเริ่ม)
- **ไฟล์ static:** ใช้ `app.mount_static("/", "web")` แทน
  `app.mount("/", StaticFiles(directory="web", html=True))` เสิร์ฟจาก Rust พร้อม `ETag` / `Last-Modified` / `304`
  เฉพาะ path ที่ไม่มี route ตรง ถ้าใส่โฟลเดอร์แบบ relative จะนับจากไฟล์ที่เรียก `mount_static`
- **GZip:** ใช้ `app.add_gzip(minimum_size=1000)` แทน `app.add_middleware(GZipMiddleware, ...)`
  ทำงานใน Rust (ระดับการบีบอัดเริ่มต้น 6 ส่วน FastAPI ใช้ 9)
- **โค้ดตอนเริ่มและตอนหยุด:** `Salama(lifespan=lifespan)` รับ `asynccontextmanager` แบบเดียวกับ FastAPI
  แต่จะเข้าครั้งเดียวบน *ทุก* event loop (สร้าง database pool หนึ่งชุดต่อ loop ตรงนี้ โค้ดหลัง `yield` ใช้ปิด pool)
  มี `@app.on_loop_startup`, `@app.on_loop_shutdown` (ต่อ loop) และ `@app.on_shutdown` (ครั้งเดียวต่อ process) ด้วย
  ทั้งหมดทำงานเมื่อกด Ctrl+C หรือได้รับ SIGTERM และทำในทุก worker
  พอร์ตจะเปิดหลังโค้ดตอนเริ่มทำงานเสร็จในทุก worker จึงไม่มี request ที่ต้องรอ
- **handler แบบ `def` รันบนเธรดของ Rust** ไม่ได้รันใน thread pool ระหว่างที่ handler แบบ `def` ทำงาน
  server จะย้าย connection อื่นของเธรดนั้นไปเธรดอื่น (tokio `block_in_place`) handler ที่ช้า (`time.sleep`,
  client ที่บล็อก) จึงไม่ทำให้คำขออื่นรอ วัดแล้ว: มี 8 คำขอหลับอยู่ใน handler แบบ `def` route เร็วยังตอบได้
  18,000–26,000 req/s (ถ้าไม่มีกลไกนี้เหลือประมาณ 100) ตั้ง `SALAMA_SYNC_MODE=inline` เพื่อรันบนเธรดตรง ๆ
  (เร็วขึ้นไม่กี่ % สำหรับ handler เล็ก ๆ แต่ handler ช้าตัวเดียวจะบล็อกเธรดนั้น) งาน I/O ยังควรใช้ `async def`
- **Pydantic model ถูกเติมค่า แต่ไม่ได้ตรวจซ้ำ** salama ตรวจชนิดของ field และข้อจำกัด
  `ge/gt/le/lt/min_length/max_length` ใน Rust แล้วสร้าง model ด้วย `model_construct` ส่วน `pattern=`,
  `@field_validator` และ custom validator อื่น **ยังไม่ถูกรัน** ตอนนี้ให้ตรวจเองใน handler
- **type hints ที่รองรับ:** `int`, `float`, `str`, `bool`, `list[...]`, `dict`, `Any`, `X | None`,
  `datetime`, `date`, `Enum` (ค่าเป็น str หรือ int), `Literal[...]` และ model ชนิดอื่น (`set`, `UUID`,
  `Decimal`, `time`) จะได้ error ตอนเริ่มที่บอกชื่อพารามิเตอร์ ให้ใช้ `str` แล้วแปลงใน handler
- **`response_model` ใช้ pydantic** ตรวจและกรองค่าที่ return (เหมือน FastAPI) route ที่ไม่ใส่จะข้ามขั้นนี้
  และแปลงเป็น JSON ใน Rust โดยตรง ซึ่งเร็วกว่า
- **มีขีดจำกัดคำขอในตัว** (uvicorn ไม่จำกัดขนาด body) ค่าเริ่มต้นคือ `Salama(max_body_bytes=16 MB,
  header_timeout=30, body_timeout=60, max_connections=10_000)` body ที่ใหญ่กว่าได้ `413` ผู้ใช้ต้องส่ง header
  ให้ครบภายใน `header_timeout` วินาที (ใช้ปิด connection keep-alive ที่ว่างอยู่ด้วย) และส่ง body ให้ครบภายใน
  `body_timeout` (ไม่งั้นได้ `408`) ถ้าเกิน `max_connections` ผู้ใช้ที่เหลือจะรอในคิว และรายงาน validation error
  สูงสุด 100 รายการ
- **dependency แบบ `yield` เห็น exception ของ handler** (ถูกโยนเข้าไปตรง `yield`) เหมือน FastAPI จึงเขียน
  `try: yield ... except: rollback()` ได้ และโค้ดปิดท้ายทุกตัวจะได้รัน แม้ตัวหนึ่งจะ error
- **ไฟล์ static ขนาดใหญ่ส่งแบบ stream** อ่านจากดิสก์ทีละ 64 KiB (ไฟล์ไม่เกิน 2 MB เก็บไว้ใน memory)
  และคำตอบที่ใหญ่เกิน 8 MB จะไม่ถูก gzip
- **Windows กับ `workers=N`:** แต่ละ worker รับ connection ด้วยเธรดของตัวเอง เพราะการลงทะเบียน socket
  ที่ใช้ร่วมกันกับ async runtime ทำให้บาง connection หายช่วงที่ worker เพิ่งเริ่ม ตั้ง `SALAMA_ACCEPT_THREAD=0`
  เพื่อกลับไปแบบเดิม
- **ค่าเริ่มต้นที่ปลอดภัยขึ้น:** `add_cors(allow_origins=["*"], allow_credentials=True)` จะถูกปฏิเสธ
  (เว็บไหนก็อ่านคำตอบของผู้ใช้ที่ล็อกอินได้) ไฟล์ static ที่ซ่อนอยู่ (`.env`, `.git/...`) ไม่ถูกเสิร์ฟ ยกเว้น
  `/.well-known/` และ `HEAD` ใช้ได้กับทุก route แบบ GET

## 4. มีเพิ่มใน salama: cache คำตอบ

FastAPI ไม่มี cache คำตอบในตัว ใน salama ใส่ `cache=วินาที` ให้ route แบบ GET:

```python
@app.get("/api/home", cache=30)
async def home(): ...

@app.get("/api/news", cache=60, vary=["Accept-Language"])   # แยกเก็บตามภาษา
async def news(accept_language: str = Header("en")): ...
```

- เก็บคำตอบที่เสร็จแล้ว (หลัง gzip) ไว้ใน Rust โดย key คือ path ที่ถอดรหัสแล้ว + query string ตามที่ส่งมา
  (`?a=1&b=2` กับ `?b=2&a=1` นับเป็นคนละรายการ) + ค่าของ header ที่ระบุใน `vary` คำขอซ้ำจะตอบโดยไม่รัน Python เลย พร้อม `X-Cache: HIT`, `Age`, `ETag` และตอบ `304`
  ให้ `If-None-Match` ส่วน `HEAD` ตอบจากข้อมูลของ GET
- เก็บเฉพาะ status 200 ที่ไม่มี `Set-Cookie` และไม่มี `Cache-Control: no-store/private`
- คำขอที่มี `Authorization`, `Proxy-Authorization` หรือ `Cookie` จะข้าม cache (คำตอบอาจเป็นข้อมูลส่วนตัว)
  ยกเว้น header นั้นอยู่ใน `vary` route ที่ cache และอ่าน header อื่น (`x_api_key: str = Header()`) ต้องใส่ header
  นั้นใน `vary` และรับพารามิเตอร์ `Request` ไม่ได้ salama จะไม่ยอมเริ่มถ้าผิดกฎนี้ เพราะคำตอบที่ cache
  จะถูกส่งให้ทุกคน และอย่าใช้ middleware ตรวจสิทธิ์ของ route ที่ cache (คำตอบจาก cache ข้าม middleware; salama จะเตือน)
- หลังเขียนข้อมูล ให้ลบของเก่า: `app.cache.invalidate(path="/api/anime/1")` (ทุก query ของ path นั้น) หรือ
  `app.cache.invalidate(prefix="/api/anime/")`, `app.cache.clear()` และ `app.cache.stats()` บอก hits, misses,
  entries, bytes
- ขนาด: `Salama(cache_max_bytes=64 MB, cache_entry_max_bytes=1 MB)` (ค่าเริ่มต้น) และไม่เกิน 10,000 รายการ
  เต็มแล้วจะลบรายการที่ใกล้หมดอายุที่สุดก่อน (ครั้งละหนึ่งในสิบ)
- ถ้า `invalidate()` เกิดขึ้นระหว่างที่ miss ของ path นั้นกำลังรัน คำตอบเก่าจะไม่ถูกเก็บ
- เมื่อใช้ `workers=N` แต่ละ process มี cache ของตัวเอง แต่ `invalidate()` และ `clear()` มีผลกับ worker ที่รันคำสั่งทันที
  แล้วส่งต่อผ่าน process หลักไปยัง worker อื่น (มีผลตามมาในเวลาไม่ถึงมิลลิวินาที ไม่ต้องใช้ Redis หรือ service อื่น)
  จำนวนที่คืนค่าเป็นของ worker นั้นเท่านั้น ถ้ามีหลายเครื่องหลัง load balancer ยังต้องหาทางส่งคำสั่งล้างกันเอง (หรือตั้ง `cache=` สั้น ๆ)
- ข้อจำกัด: คำขอที่ตอบจาก cache
  จะไม่ผ่าน middleware ของ Python และถ้ามีหลายคำขอ miss key เดียวกันพร้อมกัน แต่ละคำขอจะรัน handler เอง

### driver Postgres ที่เขียนด้วย Rust (เลือกใช้ได้)

ถ้าติดต่อฐานข้อมูลไม่ได้ (ล่ม, กำลัง restart, ไม่มี connection ว่างภายใน 30 วิ) query จะ raise
`salama.DatabaseUnavailable` ซึ่งเป็น `HTTPException` ที่ตอบ `503` พร้อม `Retry-After: 5` (catch ไว้ถ้าอยากตอบแบบอื่น)
ถ้าเปิด connection ใหม่ไม่สำเร็จ จะลองอีกครั้งหลัง 100 ms ก่อน


`salama.Postgres` คือ connection pool ที่เขียนด้วย Rust (tokio-postgres) มีหนึ่งชุดต่อ process ใช้ร่วมกันทุกเธรดและทุก
event loop ใช้ในโค้ด asyncio ธรรมดาหรือใน FastAPI ก็ได้ เมธอดเหมือน asyncpg: `fetch` (list ของ dict), `fetchrow`,
`fetchval`, `execute` (คืนจำนวนแถวที่เปลี่ยน) ใช้ placeholder `$1, $2` และเก็บ prepared statement ไว้ต่อ connection
ส่วน `fetch_json` / `fetchrow_json` แปลงแถวเป็น JSON ใน Rust แล้วคืน `RawJSON` ที่ salama เขียนลง response ตรง ๆ
ใช้เดี่ยว ๆ หรือซ้อนใน dict ก็ได้ (`{"items": await db.fetch_json(...)}`)

```python
db = Postgres("postgresql://user:pass@host/db", max_size=20)

@app.get("/api/genres")
async def genres():
    return await db.fetch_json("SELECT id, name FROM genres ORDER BY name")
```

ชนิดคอลัมน์ที่รองรับ: bool, int2/4/8, float4/8, numeric (เป็น float), text/varchar, timestamptz (datetime แบบ UTC
เขียนเป็น `...Z`), timestamp, date, json/jsonb, text[] และ int[] ชนิดอื่นให้ cast ใน SQL ถ้าผิดพลาดจะได้ `RuntimeError`
พร้อมข้อความจาก server และ SQLSTATE (เช่น `23505` เมื่อค่าซ้ำ) ตั้งจำนวนเธรดของ driver ได้ด้วย `SALAMA_PG_THREADS`
(ค่าเริ่มต้นคือครึ่งหนึ่งของจำนวน CPU)

## 5. ยังไม่มี

HTTP/2, TLS (ให้ใช้ proxy เช่น nginx หรือ Caddy ข้างหน้า), form และ file upload,
ตัวช่วยจัดการ cookie, background tasks, `TestClient`, `dependencies=` ระดับ router

## 6. ใช้ workers หรือ threads?

| Python | ใช้แบบ | เหตุผล |
|---|---|---|
| 3.14 (มี GIL) | `--workers` เท่าจำนวน CPU (ค่าเริ่มต้น) | หนึ่ง process รัน Python ได้ทีละเธรด |
| 3.14t (ไม่มี GIL) | 1 worker หลายเธรด (ค่าเริ่มต้น) | เธรดรัน Python พร้อมกันได้ และ process เดียวใช้หน่วยความจำน้อยกว่า |

จากที่วัด ทั้งสองแบบเร็วใกล้เคียงกัน และ process เดียวใช้หน่วยความจำน้อยกว่าหลาย process database pool แยกตาม event loop
ถ้าใช้หลาย workers แต่ละ process จะเปิด pool ของตัวเอง ให้ตั้งขนาด pool ให้ `workers x loops x ขนาด pool`
ไม่เกินจำนวน connection ที่ฐานข้อมูลรับได้
