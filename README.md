# salama: FastAPI-style Python APIs with a Rust core

Write your API the FastAPI way (decorators, type hints, Pydantic models); HTTP, routing, validation
and JSON run in Rust. / เขียน API แบบ FastAPI ได้เหมือนเดิม ส่วน HTTP, routing, การตรวจข้อมูล และ JSON ทำใน Rust

```bash
pip install salama pydantic        # Python 3.12 to 3.14, or 3.14t; no Rust needed
salama new myapi && cd myapi
salama run main:app --reload       # then open http://127.0.0.1:8000/docs
```

- Quickstart: [English](https://github.com/protocal8893/salama/blob/main/docs/quickstart.md) · [ภาษาไทย](https://github.com/protocal8893/salama/blob/main/docs/quickstart.th.md)
- Moving from FastAPI: [English](https://github.com/protocal8893/salama/blob/main/docs/migrate-from-fastapi.md) · [ภาษาไทย](https://github.com/protocal8893/salama/blob/main/docs/migrate-from-fastapi.th.md)
- Postgres: [English](https://github.com/protocal8893/salama/blob/main/docs/database.md) · [ภาษาไทย](https://github.com/protocal8893/salama/blob/main/docs/database.th.md)
- Logins and API keys: [English](https://github.com/protocal8893/salama/blob/main/docs/security.md) · [ภาษาไทย](https://github.com/protocal8893/salama/blob/main/docs/security.th.md)
- Forms and file uploads: [English](https://github.com/protocal8893/salama/blob/main/docs/forms.md) · [ภาษาไทย](https://github.com/protocal8893/salama/blob/main/docs/forms.th.md)
- WebSockets: [English](https://github.com/protocal8893/salama/blob/main/docs/websocket.md) · [ภาษาไทย](https://github.com/protocal8893/salama/blob/main/docs/websocket.th.md)

> Status: alpha prototype. The rest of this page (in Thai) covers the design and benchmarks.

---

## ต้นแบบ (spike) framework แบบ FastAPI ที่มีแกนเป็น Rust

ต้นแบบนี้ทดสอบแนวทางจาก รายงานวิจัยก่อนเริ่มโปรเจกต์: ผู้ใช้เขียน Python แบบ FastAPI ทุกอย่าง
(decorator + type hints + Pydantic model เดิม) แต่ส่วนที่ไม่ใช่ตัว handler ทำใน Rust ทั้งหมด

> ชื่อแพ็กเกจบน PyPI คือ `salama` (import ด้วย `from salama import Salama`, คำสั่ง `salama`)
> เดิมชื่อ `veloapi` (คลาส `Velo`) เปลี่ยนเป็น salama เมื่อ 23 ธ.ค. 2026: ทุกชื่อเปลี่ยนตามกันหมด เช่น `VeloError` เป็น `SalamaError`, ตัวแปร `VELO_*` เป็น `SALAMA_*`, `veloImg` เป็น `salamaImg` และไฟล์ `app_velo.py` เป็น `app_salama.py`
> Formerly `veloapi` (class `Velo`); renamed to salama on 2026-12-23. Every name follows: `SalamaError`, `SALAMA_*` env vars, `salamaImg`, `app_salama.py`.

## สถาปัตยกรรม

```
HTTP request ─► Rust (hyper + tokio หลายเธรด)
                 ├─ router (matchit, radix tree)
                 ├─ parse เฉพาะส่วนที่ handler ใช้ (ตาม "request plan" ที่สร้างตอน startup)
                 ├─ validate path / query / header / JSON body
                 │    └─ ไม่ผ่าน ⇒ ตอบ 422 แบบ FastAPI ทันที โดยไม่เรียก Python
                 ├─ เรียก handler ของ Python  ◄── Python ทำงานแค่ตรงนี้
                 └─ encode ผลลัพธ์เป็น JSON ใน Rust
```

| ไฟล์ | หน้าที่ |
|---|---|
| `src/lib.rs` | แกน Rust: server, router, validation, แปลงค่า Rust↔Python, JSON encoder |
| `python/salama/__init__.py` | API ฝั่ง Python: `Salama`, `@app.get/post/put/delete`, `Query`, `Header`; แปลง type hints เป็น request plan และสร้าง OpenAPI 3.1 (`/openapi.json`) |
| `python/salama/cli.py` | คำสั่ง `salama run` (`--reload`, `--workers`, `--threads`) และ `salama new` |
| `docs/` | คู่มือเริ่มต้นและการย้ายจาก FastAPI (ไทย / อังกฤษ) |
| `.github/workflows/release.yml` | CI: build wheel ทุกระบบ (3.12, 3.13, 3.14, 3.14t), ทดสอบ wheel, ขึ้น PyPI เมื่อติด tag `v*` |
| `examples/anime/seed/` | ข้อมูลทดสอบเว็บอนิเมะ: ดึงจาก AniList (`fetch_anilist.py`), ตรวจ trailer (`check_trailers.py`), สร้างผู้ใช้/รีวิว/คอมเมนต์จำลอง (`generate.py`) ใช้ทดสอบภายในเท่านั้น ดู `NOTICE.md` |
| `bench/app_salama.py`, `bench/app_fastapi.py` | แอปเดียวกันสองเวอร์ชัน (endpoint, Pydantic model, asyncpg + `Depends` เหมือนกัน) |
| `bench/run_bench.py` | สคริปต์ benchmark ด้วย `oha` |
| `bench/setup_db.sql` | สร้างฐานข้อมูล Postgres สำหรับการทดสอบแบบมี DB |
| `bench/results-*.json` | ผลการวัดดิบ |
| `tests/test_app.py` | ทดสอบแบบ end-to-end ทั้งหมด (เลือกเฉพาะบางส่วนได้) |
| `tests/app_port.py` | แอป FastAPI ธรรมดาที่เปลี่ยนแค่ import ใช้ตรวจว่าย้ายมาแล้วได้คำตอบเหมือน FastAPI |
| `python/salama/testclient.py` | `TestClient` สำหรับเขียนเทสต์ของแอป |

### ฟีเจอร์ที่มีแล้ว
- `def` handler: รันบนเธรดของ Rust โดยตรง
- `async def` handler: รันบน asyncio event loop ที่ Salama สร้างเอง (ใช้ uvloop ถ้ามี) ส่งงานข้ามเธรดด้วย `call_soon_threadsafe` แล้วให้ Rust รอผลแบบ async
- `Depends(...)` แบบ FastAPI รวม dependency ซ้อนกัน, dependency แบบ `yield` (sync/async) และ cache ต่อ request พารามิเตอร์ของ dependency ถูกรวมเข้า request plan ทำให้ Rust ตรวจให้ด้วย
- `@app.on_loop_startup`: รันโค้ดตอนเริ่มบนทุก event loop เช่นสร้าง connection pool ต่อ loop
- `Request` object (`method`, `path`, `headers`, `query_params`, `path_params`, `body`, `json()`, `url`, `client`, `state`, `app`) แค่ประกาศพารามิเตอร์ชนิด `Request`
- `Response`, `JSONResponse`, `PlainTextResponse` สำหรับตั้ง status code และ header เอง
- **cache คำตอบใน Rust** (`@app.get(..., cache=30, vary=[...])`, `app.cache.invalidate/clear/stats`): คำขอซ้ำตอบโดยไม่เรียก Python (ดู docs/migrate-from-fastapi.th.md ข้อ 4)
- **driver Postgres ใน Rust** (`salama.Postgres`: `fetch/fetchrow/fetchval/execute` แบบ asyncpg และ `fetch_json` ที่แปลงแถวเป็น JSON ใน Rust) pool เดียวใช้ร่วมทุกเธรด, เข้ารหัสด้วย TLS (`sslmode`, `sslrootcert` ใน DSN) และแก้ N+1 ด้วย `db.loader()` / `db.fetch_children()` (ดู docs/database.th.md)
- **รูปภาพเร็วอัตโนมัติ** (`app.images("/img", directory=..., sources=[...])` + `img_tag()` / `salamaImg()`): ย่อตามจอ เลือก AVIF/WebP ตาม browser เก็บ cache ใน memory และบนดิสก์ ทำใน Rust ทั้งหมด ดู docs/images.th.md
  - หน้าแรกเว็บอนิเมะ (39 รูป): 7.43 MB → 380 KB (AVIF) / 490 KB (WebP)
  - รูปที่อยู่ใน cache แล้ว: ~40,000 req/s, p50 0.9 ms (1 process)
  - แปลงครั้งแรก (โปสเตอร์ 460px, กว้าง 256): JPEG 9 ms, WebP 15 ms, AVIF 360 ms (กว้าง 512: AVIF 1.3 วิ จึงทำเบื้องหลังและส่ง WebP ไปก่อน)
- **CORS ทำใน Rust** (`app.add_cors(...)`): ตอบ preflight และเติม header โดยไม่เรียก Python
- `@app.middleware("http")` แบบ FastAPI (`request, call_next`) รันใน Python จึงเป็น "ทางช้า" ครอบ 404/422 ด้วยเมื่อแอปมี middleware
- **WebSocket** (`@app.websocket`, `WebSocket`, `WebSocketDisconnect` แบบ FastAPI) socket อยู่ใน Rust: ping/pong, idle timeout, จำกัดขนาดข้อความ, คิวส่งต่อ connection พร้อมนโยบาย client ช้า (drop/close/wait), ตรวจ Origin และ `publish(topic, ...)` ที่กระจายให้ผู้ subscribe ทุกคนใน Rust (ข้าม worker ได้) ดู docs/websocket.th.md และ examples/iot
- `app.run(workers=N)`: หลาย process ใช้ socket ที่ฟังอยู่ตัวเดียวกัน (ทำงานบน Linux และ Windows) worker จะปิดตัวเองถ้า process หลักตาย

### ตัวอย่างโค้ด

```python
from pydantic import BaseModel
from salama import Salama

class Item(BaseModel):
    name: str
    price: float
    tags: list[str] = []
    quantity: int = 1

app = Salama()

@app.get("/users/{user_id}")
def get_user(user_id: int, verbose: bool = False) -> dict:
    return {"id": user_id, "name": f"user{user_id}"}

@app.post("/items")
def create_item(item: Item) -> dict:          # ใช้ Pydantic model เดิมได้เลย
    return {"name": item.name, "total": item.price * item.quantity}

app.run("127.0.0.1", 8000)
```

## ผล benchmark (19 ธ.ค. 2026)

เครื่องที่ใช้วัด: Linux container 4 vCPU. server ได้ 2 คอร์ (FastAPI: 2 worker processes, Salama: 1 process 2 threads),
ตัวยิงโหลด `oha` ได้อีก 2 คอร์, 64 connections, ยิง 10 วินาทีต่อการทดสอบ. FastAPI ใช้ `async def` ซึ่งเป็นทางที่เร็วที่สุดของมัน

**Python 3.14.6 แบบไม่มี GIL (3.14t)** หน่วยเป็น req/s

| การทดสอบ | FastAPI + uvicorn | FastAPI + Granian | **Salama** |
|---|---|---|---|
| plaintext | 24,322 | 23,041 | **238,758 (9.8×)** |
| JSON | 23,361 | 22,336 | **241,130 (10.3×)** |
| path + query param | 19,302 | 16,210 | **204,274 (10.6×)** |
| JSON body + Pydantic model | 18,231 | 14,102 | **89,008 (4.9×)** |

**Python 3.14.6 แบบปกติ (มี GIL)**

| การทดสอบ | FastAPI + uvicorn | FastAPI + Granian | **Salama** |
|---|---|---|---|
| plaintext | 27,220 | 32,768 | **212,658 (7.8×)** |
| JSON | 26,463 | 31,775 | **181,092 (6.8×)** |
| path + query param | 21,064 | 23,189 | **104,209 (4.9×)** |
| JSON body + Pydantic model | 19,372 | 16,651 | **55,771 (2.9×)** |

ตัวเลขในวงเล็บเทียบกับ FastAPI + uvicorn. p99 latency ของทุกตัวอยู่ที่ 2–6 ms

### แบบมีฐานข้อมูล (Postgres 16 + asyncpg, `async def` + `Depends`)

server 2 คอร์, oha 1 คอร์, Postgres 1 คอร์, pool รวม 32 connections ทั้งสองฝั่ง

| การทดสอบ | FastAPI + uvicorn | FastAPI + Granian | **Salama** |
|---|---|---|---|
| **3.14t** ดึง 1 แถวตาม id | 5,278 | 3,159 | **16,918 (3.2×)** p99 9.5 ms |
| **3.14t** ดึง 20 แถวเรียงตามคะแนน | 5,521 | 2,622 | **12,425 (2.3×)** p99 12.5 ms |
| **3.14 (GIL)** ดึง 1 แถว | 7,503 | 8,375 | 7,477 (1.0×) p99 79 ms |
| **3.14 (GIL)** ดึง 20 แถว | 6,195 | 7,061 | 6,823 (1.1×) p99 59 ms |

สิ่งที่ได้เรียนรู้:
- **บน Python ที่ไม่มี GIL งานที่มี DB เร็วขึ้น 2.3–3.2 เท่า** ตรงกับที่งานวิจัยคาดไว้ (1.5–3×)
- **บน Python ที่มี GIL ถ้ารัน process เดียวจะเร็วพอ ๆ กับ FastAPI และ p99 แย่กว่า** เพราะ Python ทำงานได้ทีละเธรด ส่วน FastAPI ใช้ 2 process. แก้แล้วด้วย `workers=N` (ดูหัวข้อถัดไป)
- event loop หลายตัวบน Python ที่มี GIL ช้ากว่า loop เดียวราว 30% (แย่งกัน) จึงตั้งค่าเริ่มต้นเป็น 1 loop เมื่อมี GIL
- ถ้าไม่มี index บนคอลัมน์ที่เรียง ทุก framework ได้ ~850 req/s เท่ากันหมด เพราะ Postgres กลายเป็นคอขวด: ความเร็วของ framework ไม่มีความหมายถ้า query ช้า

### ข้อควรรู้ก่อนอ่านตัวเลข
- **เป็นการทดสอบระดับ micro** ไม่มี DB. งานวิจัยชี้ว่าเมื่อมี DB ช่องว่างจะแคบลงมาก ขั้นต่อไปต้องวัดแบบมี Postgres
- **Salama น่าจะติดเพดานของตัวยิงโหลด** ที่ราว 240K req/s (oha มีแค่ 2 คอร์) ตัวเลขจริงอาจสูงกว่านี้
- **Salama ยังไม่ทำงานบางอย่างที่ FastAPI ทำ** เช่น middleware, dependency injection, response model validation, async handler ตัวเลขจะลดลงบ้างเมื่อเพิ่มฟีเจอร์เหล่านี้
- **บทเรียนสำคัญ:** รอบแรก Salama บน 3.14t ช้ากว่า FastAPI (~19K req/s) เพราะ PyO3 สร้างและทำลาย Python thread state ใหม่ทุก request พอให้แต่ละเธรดของ tokio ถือ thread state ไว้ถาวร ความเร็วเพิ่มขึ้นกว่า 10 เท่า (ดู `on_thread_start` ใน `src/lib.rs`)
- ทาง body validation ยังช้ากว่าทางอื่น เพราะยังสร้าง Pydantic object ใน Python (`model_construct`) และ clone ค่า JSON. เป็นจุดที่ควรปรับต่อ

### Python ที่มี GIL + โหมดหลาย process (`workers=2`, Rust 1 เธรดต่อ process)

| การทดสอบ | FastAPI + uvicorn (2 workers) | Salama 1 process | **Salama 2 workers** |
|---|---|---|---|
| plaintext | 24,293 | 189,109 | **207,987 (8.6×)** |
| JSON | 23,856 | 229,386 | **251,014 (10.5×)** |
| path + query | 19,593 | 102,416 | **240,892 (12.3×)** |
| JSON body + Pydantic | 18,506 | 44,436 | **93,293 (5.0×)** |
| DB ดึง 1 แถว | 6,755 | 6,336 | **16,451 (2.4×)** p99 12 ms |
| DB ดึง 20 แถว | 5,190 | 5,363 | **12,695 (2.4×)** p99 11 ms |

ข้อสรุป: บน Python ปกติให้ใช้ `workers` เท่าจำนวนคอร์ บน Python ที่ไม่มี GIL ใช้ process เดียวหลายเธรด ความเร็วออกมาใกล้เคียงกันทั้งสองแบบ

### ต้นทุนของ middleware (Python 3.14t, req/s)

| middleware | FastAPI JSON | Salama JSON | FastAPI DB 1 แถว | Salama DB 1 แถว |
|---|---|---|---|---|
| ไม่มี | 21,771 | 188,442 | 4,917 | 13,417 |
| CORS | 19,859 | 222,677 (CORS ทำใน Rust) | 3,962 | 14,576 |
| middleware เขียนด้วย Python | 8,399 | 48,226 | 3,142 | 12,431 |

- CORS ที่ทำใน Rust แทบไม่มีต้นทุน (ส่วนต่างอยู่ในช่วงความแกว่งของการวัด)
- middleware ที่เขียนด้วย Python ทำให้ทั้งสองตัวช้าลงมาก (FastAPI −61%, Salama −74% ในงาน JSON) เพราะต้องสร้าง Request/Response object ใน Python และ route กลายเป็น async. แต่ Salama ยังเร็วกว่า 5.7 เท่า
- บทเรียน: middleware ที่ใช้บ่อย (CORS, GZip, auth header, rate limit, request id) ควรทำใน Rust แล้วให้ Python ตั้งค่าเท่านั้น

## สำหรับผู้พัฒนา salama: build จากซอร์ส

ผู้ใช้ทั่วไปไม่ต้องทำส่วนนี้ (ใช้ `pip install salama`) ส่วนนี้สำหรับคนที่แก้โค้ดของ salama เอง

ต้องมี: Rust (https://rustup.rs), Python 3.12 ขึ้นไป (หรือ 3.14t), `uv` หรือ `pip`

```powershell
cd D:\projects\api-language\prototype
uv venv -p 3.14 .venv              # หรือ -p 3.14t สำหรับแบบไม่มี GIL
.venv\Scripts\activate
uv pip install maturin fastapi uvicorn[standard] granian pydantic
maturin develop --release           # build แกน Rust และติดตั้ง salama ลงใน venv

salama run bench\app_salama.py:app --port 8001   # แล้วเปิด http://127.0.0.1:8001/docs
maturin build --release             # สร้างไฟล์ wheel ใน target\wheels สำหรับแจกจ่าย
```

รันชุดทดสอบ (ข้อ DB จะถูกข้ามถ้าไม่มี Postgres ที่ 127.0.0.1:5432)

```powershell
uv pip install asyncpg httpx
psql -U postgres -f bench\setup_db.sql      # สร้างฐานข้อมูล bench ครั้งเดียว
python tests\test_app.py             # ทั้งหมด
python tests\test_app.py port cli    # เฉพาะบางส่วน: basic errors phase1 cache audit images db lifespan slow_start stream ws port form security request links compat mount ported blog answer guards session frontend asgi loops cli
```

รัน benchmark (ต้องติดตั้ง `oha` ก่อน: `winget install hatoo.oha` หรือ `cargo install oha`)

```powershell
python bench\run_bench.py --python .venv\Scripts\python.exe --cores 2 --duration 10
# เฉพาะบางการทดสอบ:  --scenarios json,db-single-row
# ใช้ฐานข้อมูลที่อื่น:  set BENCH_DSN=postgresql://user:pass@host:5432/bench
```

บน Windows สคริปต์จะไม่ล็อกคอร์ (ไม่มี `taskset`) และ uvicorn จะใช้ asyncio แทน uvloop ผลจึงแกว่งกว่าบน Linux

## ข้อจำกัดของต้นแบบ
- HTTP/1.1 + WebSocket เท่านั้น ไม่มี TLS / HTTP/2
- `Request.body` อ่านเป็นก้อนเดียว (ยังไม่ stream)
- โหมดหลาย process ใช้ socket เดียวกัน บน Linux การกระจายงานไปแต่ละ process อาจไม่เท่ากันเมื่อโหลดต่ำ
- ตัวห่อ `Depends` ยังเป็น closure ทั่วไป ยังไม่ได้ generate โค้ดเฉพาะ route แบบ Elysia
- ชนิดข้อมูลและกฎที่ Rust ตรวจเองไม่ได้ (custom validator, `pattern=`, `UUID`, alias ฯลฯ) ส่งให้ pydantic ตรวจใน Python จึงช้ากว่าทางปกติ

## ขั้นต่อไปที่แนะนำ
1. ~~ทดสอบ build และรันบน Windows~~ ทำแล้ว (19 ธ.ค. 2026)
2. ลองย้ายแอป FastAPI จริงสักตัวมารันบน Salama เพื่อหาฟีเจอร์ที่ยังขาด
3. middleware ใน Rust ที่ใช้บ่อย: GZip, request id, rate limit
4. ลดต้นทุนทาง body validation (สร้าง object โดยตรงจาก Rust, ไม่ clone JSON)
