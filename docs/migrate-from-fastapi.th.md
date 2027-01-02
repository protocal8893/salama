# ย้ายแอปจาก FastAPI

[English](migrate-from-fastapi.md)

โค้ด FastAPI ส่วนใหญ่รันได้เลยหลังเปลี่ยน import หน้านี้บอกว่าอะไรเหมือนเดิม อะไรต่าง และอะไรที่ยังไม่มี

## 1. เปลี่ยน import

คำสั่ง `salama migrate` แก้ให้ทั้งโปรเจกต์ (มีตั้งแต่รุ่น 0.0.19):

```
salama migrate .            # แสดงจุดที่จะแก้ และจุดที่ต้องดูเอง
salama migrate . --write    # แก้ไฟล์จริง
```

คำสั่งนี้อ่านไฟล์โดยไม่รันโค้ด และแก้เฉพาะ import กับชื่อ `FastAPI` ถ้า import ไหนยังไม่มีใน salama จะปล่อยไว้ตามเดิมแล้วแจ้งให้ทราบ
รวมถึงตัวเลือก ไลบรารี และคำสั่งเปิดเซิร์ฟเวอร์ที่ต้องแก้เอง ถ้าอยากแก้เองทั้งหมด ทำแบบนี้:

```python
# เดิม
from fastapi import FastAPI, APIRouter, Depends, Header, HTTPException, Path, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
app = FastAPI(title="Shop")

# ใหม่
from salama import Salama, APIRouter, Depends, Header, HTTPException, Path, Query, Request, status
from salama.middleware.cors import CORSMiddleware
from salama.responses import JSONResponse, RedirectResponse
app = Salama(title="Shop")
```

ชื่อโมดูลเหมือนกัน: `salama.responses`, `.status`, `.exceptions`, `.testclient`, `.staticfiles`,
`.concurrency`, `.encoders`, `.security`, `.templating`, `.background`, `.middleware.cors`, `.middleware.gzip`, `.middleware.base`, `.middleware.sessions`, `.middleware.trustedhost`, `.middleware.httpsredirect`, `.requests`, `.routing`, `.sse`, `.types` ชื่อที่ import จาก
`starlette` ก็อยู่ที่เดียวกัน ตัวอย่างทั้งแอปอยู่ที่ [`tests/ported/shop`](https://github.com/protocal8893/salama/tree/main/tests/ported/shop)
เป็นแอป FastAPI ที่ชุดเทสต์นำมารันบน salama โดยเปลี่ยนแค่ import

รันด้วย `salama run main:app` แทน `uvicorn main:app`

## 2. สิ่งที่เหมือนเดิม

| FastAPI | salama |
|---|---|
| `@app.get / post / put / patch / delete / api_route` พร้อม `response_model=`, `status_code=`, `tags=`, `dependencies=`, `response_class=`, `responses=`, `response_model_exclude_none=`... | เหมือนเดิม |
| ใส่ `-> Model` แล้วกรองคำตอบและขึ้นในเอกสารให้ | เหมือนเดิม |
| `APIRouter(prefix=, tags=, dependencies=)` และ `app.include_router(router, ...)` | เหมือนเดิม |
| `@app.exception_handler(MyError)` รวมถึง `RequestValidationError` | เหมือนเดิม |
| `app.frontend("/", directory="dist")` สำหรับหน้าเว็บ React หรือ Vue ที่ build แล้ว ใช้กับ router ก็ได้ | เหมือนกัน เสิร์ฟจาก Rust (ดูเรื่อง `dependencies=` และ middleware ในหมายเหตุด้านล่าง) |
| `generate_unique_id_function=`, `operation_id=`, `fastapi.routing.APIRoute` และการวน `app.routes` เพื่อตั้ง `operation_id` | เหมือนกัน จาก `salama.routing` |
| `APIRouter(route_class=MyRoute)` ที่มี `get_route_handler()` ของตัวเอง, `router.routes`, `add_api_route`, `router.url_path_for` | เหมือนกัน |
| handler ที่ใช้ `yield`: ส่ง JSON ทีละบรรทัด หรือส่ง event ด้วย `response_class=EventSourceResponse` และ `ServerSentEvent` จาก `fastapi.sse` | เหมือนกัน จาก `salama.sse` |
| `StaticFiles(html=True)` ที่มี `404.html` และคลาสลูกที่มี `get_response()` ของตัวเอง | เหมือนกัน เฉพาะคลาสลูกที่ทำงานใน Python |
| `response.body`, `await response(scope, receive, send)` ใน ASGI middleware และ `Request(scope)` | เหมือนกัน แต่ `Request(scope)` ไม่มี body |
| `app.mount("/admin", admin_app)`: แอป `Salama` อีกตัวที่มี middleware, exception handler และ `/admin/docs` ของตัวเอง | เหมือนเดิม `lifespan` ของแอปย่อยก็ไม่ทำงานเหมือนกัน และ salama จะเตือนตอนเริ่มแอป |
| `Jinja2Templates`, `TemplateResponse(request, "page.html", {...})` และ `url_for` ใน template (ต้องมี `jinja2`) | เหมือนเดิม |
| SQLAlchemy (`Session` จาก dependency แบบ `yield` และแถวข้อมูลที่ใช้ `from_attributes`) และ PyJWT | เหมือนเดิม ดูแอป FastAPI ตัวอย่างที่ใช้ทั้งสองตัวได้ที่ [`tests/ported_blog`](https://github.com/protocal8893/salama/tree/main/tests/ported_blog) |
| `BackgroundTask` ผ่าน `background=` ของ response | เหมือนเดิม |
| `BackgroundTasks`, พารามิเตอร์ `response: Response`, `response.set_cookie(...)` | เหมือนเดิม |
| model เดียวรับ query, header หรือ cookie ทั้งหมด: `Annotated[Filters, Query()]` | เหมือนเดิม |
| `jsonable_encoder` และ `default_response_class=`, `contact=`, `servers=`, `swagger_ui_parameters=`... ของแอป | เหมือนเดิม |
| `await request.json()`, `await request.body()`, `request.stream()`, `request.query_params.getlist()` | เหมือนเดิม และไม่ใส่ `await` ก็ได้ |
| `Query / Header / Cookie / Body(alias=, pattern=, embed=...)`, `Depends()` แบบไม่ใส่อะไร | เหมือนเดิม |
| `fastapi.security` (OAuth2, Bearer, Basic, API key), `Security(scopes=)`, `SecurityScopes` | เหมือนเดิม import จาก `salama.security` ดู[ล็อกอิน](security.th.md) |
| `Form()`, `File()`, `UploadFile`, form model, `await request.form()` | เหมือนเดิม ไม่ต้องใช้ `python-multipart` แต่ไฟล์ที่อัปโหลดเก็บใน RAM ไม่เกิน `max_body_bytes` (16 MB) ดู[ฟอร์ม](forms.th.md) |
| `/files/{name:path}` และ `/items` พาไป `/items/` (หรือกลับกัน) เมื่อมีแค่อีกแบบ | เหมือนเดิม |
| `TestClient(app)` (ต้องมี `httpx`) และ `app.dependency_overrides` | เหมือนเดิม แต่วิ่งผ่านพอร์ตจริงในเครื่อง |
| `raise HTTPException(404, "Not found", headers=...)` ใน handler และ dependency | ได้ response เหมือนกัน |
| พารามิเตอร์ path, query, header จาก type hints, `Query()`, `Header()`, `Path()`, `Annotated[...]` | เหมือนเดิม |
| `Query(ge=1, le=100)`, `Field(ge=, gt=, le=, lt=, min_length=, max_length=)` | เหมือนเดิม ตรวจใน Rust |
| query แบบ `list[str]` (`?tag=a&tag=b`) ด้วย `Query()` | เหมือนเดิม |
| `datetime`, `date` (ISO 8601), `Enum`, `Literal[...]` | เหมือนเดิม ตรวจใน Rust |
| `UUID`, `Decimal`, `set[...]`, `HttpUrl`, union, `@field_validator`, `pattern=`, alias, `model_config` | เหมือนเดิม ตรวจด้วย pydantic |
| ใช้ Pydantic model (หรือ dataclass, TypedDict) เป็น JSON body | เหมือนเดิม |
| error `422` ที่มี `loc` / `msg` / `type` | รูปแบบเดียวกัน |
| handler แบบ `def` และ `async def` | เหมือนเดิม (ดูเรื่องเธรดด้านล่าง) |
| `Depends(...)` ซ้อนกันได้, แบบ `yield`, cache ต่อ request | เหมือนเดิม |
| `Request` (`method`, `path`, `headers`, `query_params`, `path_params`, `cookies`, `body`, `json()`) | ชื่อเดียวกัน |
| `request.url`, `base_url`, `client`, `state`, `app` และ `app.state` ใช้กับ `WebSocket` ได้ด้วย | เหมือนเดิม |
| `request.url_for("item", item_id=5)`, `app.url_path_for()`, `name=` ของ route หรือของ `mount()` | เหมือนเดิม และเข้ารหัสค่าให้ ลิงก์ที่มีช่องว่างหรือภาษาไทยจึงใช้ได้ |
| `TestClient.websocket_connect()`, `WebSocketException` | เหมือนเดิม |
| `Response`, `JSONResponse`, `PlainTextResponse`, `HTMLResponse` พร้อม `status_code` และ `headers` | เหมือนเดิม |
| `@app.middleware("http")` แบบ `(request, call_next)` และคลาส `BaseHTTPMiddleware` ผ่าน `add_middleware` | เหมือนเดิม |
| ASGI middleware (`async def __call__(self, scope, receive, send)`) ครอบ WebSocket ด้วย และ `request.scope` | เหมือนเดิม มีข้อจำกัดในหัวข้อ 3 |
| `/docs` และ `/openapi.json` | เหมือนเดิม |

## 3. สิ่งที่ต่าง

- **CORS:** ใช้ `app.add_middleware(CORSMiddleware, allow_origins=[...])` ได้ หรือเขียนสั้น ๆ ว่า
  `app.add_cors(allow_origins=[...], allow_credentials=True)` ทั้งสองแบบทำงานใน Rust และแทบไม่มีต้นทุน
  ยังไม่รองรับ `allow_origin_regex`
- **ASGI middleware:** ใช้ `app.add_middleware(SomeASGIMiddleware, option=...)` ได้ ทั้งคลาสที่เขียนเองและของไลบรารี
  (ลองแล้ว: ของ Starlette, `ProxyHeadersMiddleware` ของ uvicorn และ `SentryAsgiMiddleware`) แต่ salama อ่าน เลือก route
  และตรวจข้อมูลเสร็จก่อนที่ middleware จะรัน ดังนั้น
  - สิ่งที่ใส่ใน `scope["state"]`, `scope["user"]`, `scope["headers"]` ฯลฯ จะเห็นใน `request` แต่พารามิเตอร์ `Header()`
    ของ handler ยังเป็นค่าที่ client ส่งมา
  - ถ้าแก้ path, method หรือ body จะได้ error 500 ที่บอกสาเหตุใน log ไม่ใช่ถูกข้ามไปเงียบ ๆ
  - ไม่เห็น `mount_static`, `frontend()`, คำตอบจาก `cache=` และข้อความจาก `publish()` และไม่ได้รับข้อความ `lifespan`
  - ถ้าใช้ร่วมกับ middleware แบบ `def` ต้องเปลี่ยนตัวนั้นเป็น `async def`
  - มีต้นทุนเป็นเวลา Python ทุก request ส่วน CORS, gzip, trusted host และ HTTPS ให้ใช้คลาสใน `salama.middleware` ซึ่งรันใน Rust
- **SQLAlchemy แบบ async:** `create_async_engine` ที่ประกาศไว้บนสุดของไฟล์ใช้ได้เลย แต่การเชื่อมต่อแต่ละเส้นใช้ได้เฉพาะ event loop
  ที่เปิดมันขึ้นมา และบน Python แบบ free-threaded (3.14t) salama มีหนึ่ง loop ต่อหนึ่ง core แอปแบบนี้ salama จึงใช้ loop เดียว
  และบอกไว้ตอนเริ่ม ถ้าอยากใช้ครบทุก core ให้แต่ละ loop มีการเชื่อมต่อของตัวเอง:
  `create_async_engine(URL, poolclass=PerLoopPool, pool_size=2, max_overflow=2)` โดย
  `from salama.sqlalchemy import PerLoopPool` ขนาดนี้นับต่อ loop ให้คุม `loops x (pool_size + max_overflow)` ไม่ให้เกินที่ฐานข้อมูลรับได้
  client แบบ async ตัวอื่น (เช่น Redis หรือ HTTP) ที่สร้างไว้บนสุดของไฟล์ก็มีข้อจำกัดเดียวกัน แต่ salama ตรวจไม่เจอ
  ให้สร้างใน lifespan หรือรันด้วย `loops=1`
- **Session:** `app.add_middleware(SessionMiddleware, secret_key=...)` ทำให้ใช้ `request.session` ได้ โดยไม่ต้องติดตั้ง
  `itsdangerous` ผู้ใช้อ่านข้อมูลในคุกกี้ได้ แต่แก้ไม่ได้ ถ้าแก้ค่าที่อยู่ข้างใน เช่น `request.session["cart"].append(3)`
  ให้เรียก `request.session.mark_modified()` ด้วย middleware ทุกตัวใช้ session ได้ ไม่ว่าจะเพิ่มตามลำดับไหน
- **`TrustedHostMiddleware` และ `HTTPSRedirectMiddleware`** ทำงานใน Rust ก่อนทุกอย่าง จึงคุมไฟล์ static, คำตอบจาก cache
  และ WebSocket ด้วย salama รับแค่ http และรู้ว่าผู้ใช้มาทาง https จาก `X-Forwarded-Proto` ของ proxy ที่อยู่ใน
  `trusted_proxies` ถ้าไม่ได้ใส่ proxy นั้นไว้ `HTTPSRedirectMiddleware` จะ redirect วนไม่จบ
- **route แบบ `def` รันใน thread** ถ้ามี middleware หรือ dependency แบบ `async def` จะรันพร้อมกันได้ 40 คำขอต่อ event loop
  ส่วน *dependency* แบบ `def` ของ route แบบ `async def` จะรันบน event loop ถ้าต้องรออะไร เช่น query ฐานข้อมูล
  ให้เขียน dependency เป็น `async def` หรือเขียน route เป็น `def`
- **middleware เห็นทุกคำตอบ ยกเว้น**ไฟล์ static, การ redirect ไป `/items/`, `413` และคำตอบจาก cache เพราะ Rust ตอบเอง
  ถ้าแอปไม่มี middleware และไม่มี exception handler ของเรื่องนั้น path ที่ไม่มีและข้อมูลที่ผิดจะตอบจาก Rust
  โดยไม่เรียก Python เลย ถ้ามี route แบบ `async def` middleware ทุกตัวต้องเป็น `async def` ด้วย
  (salama จะบอกตอนเริ่ม)
- **หน้าเว็บ (frontend):** `app.frontend()` ไม่รัน `@app.middleware("http")` ให้ไฟล์เหล่านี้ และถ้าแอปหรือ router มี `dependencies=[...]`
  salama จะแจ้ง error ตั้งแต่เริ่ม เพราะไฟล์จะถูกส่งออกไปโดยไม่ผ่านการตรวจ (FastAPI รันให้)
- **OpenAPI:** operation id เป็นแบบเดียวกับ FastAPI (`read_item_items__item_id__get`) โค้ดฝั่งหน้าเว็บที่สร้างจากเอกสารนี้จึงใช้ชื่อเดิมได้
  ก่อน 0.0.12 ใช้แค่ชื่อฟังก์ชัน
- **ไฟล์ static:** ใช้ `app.mount("/", StaticFiles(directory="web"))` ได้ หรือเขียนสั้น ๆ ว่า
  `app.mount_static("/", "web")` เสิร์ฟจาก Rust พร้อม `ETag` / `Last-Modified` / `304`
  เฉพาะ path ที่ไม่มี route ตรง ถ้าใส่โฟลเดอร์แบบ relative จะนับจากไฟล์ที่เรียก `mount_static`
- **GZip:** ใช้ `app.add_middleware(GZipMiddleware, ...)` หรือ `app.add_gzip(minimum_size=1000)`
  ทำงานใน Rust (ระดับการบีบอัดเริ่มต้น 6 ส่วน FastAPI ใช้ 9)
- **dependency แบบ `yield` ปิดหลังแปลงคำตอบเสร็จ** `response_model` จึงยังโหลดข้อมูลที่เกี่ยวข้องจากฐานข้อมูลได้
  ส่วน `StreamingResponse` ส่งข้อมูลหลังจากนั้น ให้เปิดสิ่งที่ stream ต้องอ่านไว้ใน generator เอง
- **โค้ดตอนเริ่มและตอนหยุด:** `Salama(lifespan=lifespan)` รับ `asynccontextmanager` แบบเดียวกับ FastAPI
  แต่จะเข้าครั้งเดียวบน *ทุก* event loop (สร้าง database pool หนึ่งชุดต่อ loop ตรงนี้ โค้ดหลัง `yield` ใช้ปิด pool)
  มี `@app.on_loop_startup`, `@app.on_loop_shutdown` (ต่อ loop) และ `@app.on_shutdown` (ครั้งเดียวต่อ process) ด้วย
  ทั้งหมดทำงานเมื่อกด Ctrl+C หรือได้รับ SIGTERM และทำในทุก worker
  พอร์ตจะเปิดหลังโค้ดตอนเริ่มทำงานเสร็จในทุก worker จึงไม่มี request ที่ต้องรอ
- **handler แบบ `def` รันบนเธรดของ Rust** ไม่ได้รันใน thread pool handler ที่เร็ว (เฉลี่ยไม่ถึง 500 µs หรือ 40 µs บน Windows
  และแทบไม่ได้รออะไร) รันบนเธรดที่อ่านคำขอโดยตรง ส่วน handler อื่น server จะย้าย connection ของเธรดนั้น
  ไปเธรดอื่นก่อน (tokio `block_in_place`) handler ที่ช้า (`time.sleep`, client ที่บล็อก) จึงไม่ทำให้คำขออื่นรอ
  salama จับเวลาแต่ละ route แล้วเลือกให้เอง ถ้า handler ที่ปกติเร็วเกิดบล็อกขึ้นมา ตัวเฝ้าดูจะรู้ภายในไม่กี่มิลลิวินาที
  แล้วให้เธรดสำรองรับ connection อื่นต่อ `SALAMA_SYNC_MODE=block` คือย้ายทุกครั้ง `inline` คือไม่ย้ายเลย
  (handler ช้าตัวเดียวจะค้างทั้งเธรด) งาน I/O ยังควรใช้ `async def`
- **Rust ตรวจเท่าที่ตรวจได้ ที่เหลือให้ pydantic ตรวจ** ชนิดของ field และ `ge/gt/le/lt/min_length/max_length`
  ตรวจใน Rust แล้วเติมค่าลง model โดยไม่รัน pydantic ถ้า model มีมากกว่านั้น (`@field_validator`, `pattern=`,
  alias, `model_config` หรือชนิดอย่าง `UUID`) pydantic จะตรวจทั้งก้อนใน Python แทน ได้ผลเหมือน FastAPI แต่ช้าลงเล็กน้อย
- **Rust เข้มกว่าเรื่องตัวเลขใน JSON:** `{"price": "9.99"}` หรือ `{"quantity": 2.0}` สำหรับ `int` จะได้ `422`
  ส่วน pydantic จะแปลงให้ ให้ส่งตัวเลขเป็นตัวเลข
- **`app.state` ใน lifespan:** ค่าที่ lifespan เก็บไว้ (`app.state.pool = ...`) หรือ `yield` ออกมาเป็น dict (จะไปอยู่ใน
  `request.state`) จะแยกเก็บตาม event loop และ handler จะได้ค่าของ loop ที่ตัวเองทำงานอยู่ pool ที่สร้างใน lifespan
  จึงใช้ได้โดยไม่ต้องแก้โค้ด ส่วนค่าที่ตั้งจากที่อื่นใช้ร่วมกันทั้ง process
- **เมื่ออยู่หลัง proxy** ค่า `request.client` และ `https` ใน `request.url` มาจาก `X-Forwarded-For` กับ
  `X-Forwarded-Proto` แต่เชื่อเฉพาะที่ proxy ที่ไว้ใจส่งมา ค่าเริ่มต้นคือ proxy ในเครื่องเดียวกัน เหมือน uvicorn
  ถ้า proxy อยู่ที่อื่น (Docker, load balancer) ใช้ `Salama(trusted_proxies=["172.16.0.0/12"])` ส่วน `"*"` คือเชื่อทุกคน
  ใช้เฉพาะเมื่อคนนอกต่อเข้าเซิร์ฟเวอร์ตรง ๆ ไม่ได้ เพราะใครก็เขียน header พวกนี้เองได้
- **`request.url.path` เป็นแบบที่ส่งมาจริง:** ได้ `/a%20b` ส่วน FastAPI ได้ `/a b` การจับคู่ route ก็ใช้แบบเดียวกัน
  การเช็ก path ใน middleware จึงเห็นตรงกับที่ router เห็น
- **error มาเป็นสองรอบ:** salama แจ้งสิ่งที่ Rust ตรวจ (ชนิดข้อมูล, ขอบเขต) ก่อน เมื่อถูกแล้วจึงแจ้งสิ่งที่ pydantic
  ตรวจ (`pattern=`, validator) ส่วน FastAPI รวมไว้ใน 422 เดียว
- **error ที่ไม่มีใครจัดการ** ได้ `{"detail": "Internal Server Error"}` ไม่ใช่ข้อความล้วน
- **`TestClient(app)` ที่ไม่ใช้ `with` ก็รัน lifespan** ตอนส่งคำขอแรก ส่วน FastAPI รันเฉพาะ `with TestClient(app)`
- **handler ที่ return `str` จะส่งเป็น JSON** คือ `"hi"` ที่มีเครื่องหมายคำพูด เหมือน FastAPI (salama ถึงรุ่น 0.0.17 ส่งเป็น
  ข้อความธรรมดา) ถ้าต้องการข้อความธรรมดา ใส่ `response_class=PlainTextResponse` (หรือ `HTMLResponse`) ให้ route
  หรือ return `Response("hi")`
- **ใน route แบบ `def`** exception handler ที่เป็น `async def` ต้องไม่รออะไร (`await`)
- **`response_model` (หรือ `-> Model`) ใช้ pydantic** ตรวจและกรองค่าที่ return (เหมือน FastAPI) route ที่ไม่ใส่จะข้ามขั้นนี้
  และแปลงเป็น JSON ใน Rust โดยตรง ซึ่งเร็วกว่า ถ้าใส่ `-> Model` แต่ไม่อยากให้กรอง ใช้ `response_model=None`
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

HTTP/2 และ TLS (ให้ใช้ proxy เช่น nginx หรือ Caddy ข้างหน้า) ส่วนการ mount ใช้ได้กับแอป `Salama` เท่านั้น ไม่ใช่แอป ASGI หรือ WSGI ของ framework อื่น

## 6. ใช้ workers หรือ threads?

| Python | ใช้แบบ | เหตุผล |
|---|---|---|
| 3.12 ถึง 3.14 (มี GIL) | `--workers` เท่าจำนวน CPU (ค่าเริ่มต้น) | หนึ่ง process รัน Python ได้ทีละเธรด แต่ละ process มีหน่วยความจำของตัวเอง list หรือ dict ในโค้ดจึงไม่ได้ใช้ร่วมกัน ให้เก็บข้อมูลในฐานข้อมูล |
| 3.14t (ไม่มี GIL) | 1 worker หลายเธรด (ค่าเริ่มต้น) | เธรดรัน Python พร้อมกันได้ และ process เดียวใช้หน่วยความจำน้อยกว่า |

จากที่วัด ทั้งสองแบบเร็วใกล้เคียงกัน และ process เดียวใช้หน่วยความจำน้อยกว่าหลาย process database pool แยกตาม event loop
ถ้าใช้หลาย workers แต่ละ process จะเปิด pool ของตัวเอง ให้ตั้งขนาด pool ให้ `workers x loops x ขนาด pool`
ไม่เกินจำนวน connection ที่ฐานข้อมูลรับได้
