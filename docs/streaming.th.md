# ส่งคำตอบแบบ streaming ด้วย veloapi

[English](streaming.md)

ส่งคำตอบทีละส่วน เช่น token จาก LLM, server-sent events, ความคืบหน้างาน, ไฟล์ export ขนาดใหญ่
veloapi มีเครื่องมือ 3 แบบ:

| | ส่งอะไร | Python ทำงานทุก chunk ไหม |
|---|---|---|
| `StreamingResponse` | สิ่งที่ generator yield ออกมา | ใช่ |
| `EventSourceResponse` | server-sent events จาก generator | ใช่ |
| `ProxyStream` | คำตอบของ server อื่น ส่งต่อโดย Rust | ไม่ |

## StreamingResponse

```python
import asyncio
from veloapi import StreamingResponse

@app.get("/count")
async def count():
    async def numbers():
        for i in range(10):
            yield f"{i}\n"            # str หรือ bytes
            await asyncio.sleep(1)
    return StreamingResponse(numbers())
```

ใช้เหมือน `StreamingResponse(content, status_code, headers, media_type)` ของ FastAPI และมีเพิ่มดังนี้

- **ใช้ได้ทั้งสองแบบ** async generator ทำงานบน event loop ส่วน sync generator ได้ thread ของตัวเอง
  handler แบบ `def` ก็คืน async generator ได้
- **Backpressure** มี chunk รอ client ที่อ่านช้าได้ไม่เกิน `buffer` ชิ้น (ค่าเริ่มต้น 16) เกินนั้น
  generator จะรอ client ที่หยุดอ่านจึงไม่ทำให้หน่วยความจำของ server เต็ม
- **เมื่อ client ปิดการเชื่อมต่อ** async generator ถูกยกเลิกทันที: เกิด `CancelledError` ตรงจุดที่มันรอ
  แล้วบล็อก `finally` ทำงาน จึงควรปิดสิ่งที่เปิดไว้ตรงนั้น (request ไป upstream, cursor ฐานข้อมูล)
  ส่วน sync generator หยุดที่ `yield` ถัดไป
- **`timeout=` วินาที** ครบเวลาแล้ว stream จบ
- **error กลางทาง** บรรทัดสถานะถูกส่งไปแล้ว error จึงกลายเป็น 500 ไม่ได้ ส่วนที่ส่งไปแล้วยังอยู่
  จากนั้นการเชื่อมต่อถูกตัด client จึงรู้ว่าได้คำตอบไม่ครบ (ไม่ใช่เห็นเป็นจบปกติ) และ error ถูกบันทึก log
- **รวม chunk** chunk ที่ generator yield ติดกันโดยไม่รออะไรคั่น (เช่นหลาย token ที่มาในการอ่าน network
  ครั้งเดียว) ถูกส่งเป็นการเขียนครั้งเดียว ไม่มีอะไรถูกหน่วง: ส่งทันทีที่ generator เริ่มรอ chunk เล็กๆ
  จำนวนมากจึงมีต้นทุนต่ำ
- **ไม่บีบอัด ไม่ cache** `add_gzip` และ `cache=` ไม่แตะ stream

## Server-sent events

```python
from veloapi import EventSourceResponse

@app.get("/events")
async def events():
    async def gen():
        yield "ข้อความธรรมดา"
        yield {"event": "price", "id": "42", "data": {"sku": "A1", "price": 990}}   # data เป็น dict -> JSON
        yield {"comment": "บรรทัด comment"}
    return EventSourceResponse(gen(), ping=15, retry=3000)
```

- event หนึ่งรายการเป็น `str` (ตัวข้อมูล) หรือ dict ที่มี `data`, `event`, `id`, `retry`, `comment`
  ตัวใดก็ได้ ข้อมูลหลายบรรทัดถูกแยกเป็นหลายบรรทัด `data:`
- `ping=15` ส่ง comment `: ping` เมื่อเงียบไป 15 วินาที เพื่อไม่ให้ proxy และ browser ตัดการเชื่อมต่อ
- `retry=` กำหนดเวลา (ms) ที่ browser รอก่อนเชื่อมต่อใหม่
- header ที่ใส่ให้คือ `Content-Type: text/event-stream`, `Cache-Control: no-cache` และ
  `X-Accel-Buffering: no` (กัน nginx เก็บ buffer)
- `format_sse(event)` คืนข้อความของ event หนึ่งรายการ ถ้าต้องการประกอบ stream เอง

## ProxyStream: ส่งต่อ stream จาก server อื่นด้วย Rust

gateway ที่อยู่หน้า LLM, วิดีโอ หรือไฟล์ใหญ่ ส่วนใหญ่แค่ส่ง bytes ต่อ `ProxyStream` ทำงานนี้ใน Rust:
เปิด request ไป upstream แล้วส่งต่อทีละส่วนทันทีที่มาถึง Python ไม่ถูกเรียกทุก chunk และไม่ถือ GIL
ระหว่างนั้น

```python
from veloapi import ProxyStream

@app.post("/v1/chat/completions")
def chat(body: ChatIn):
    def log_usage(stats, captured):          # เรียกครั้งเดียวตอนจบ (บน thread ของ Rust)
        usage.add(stats["matches"], stats["outcome"])
    return ProxyStream(
        "http://llm-a:8080/v1/chat/completions",
        fallback=["http://llm-b:8080/v1/chat/completions"],
        json=body.model_dump(),
        headers={"authorization": f"Bearer {UPSTREAM_KEY}"},
        first_byte_timeout=30, idle_timeout=60,
        count='"content"', done_marker="data: [DONE]",
        error_tail='data: {"error":{"message":"upstream stopped"}}\n\n',
        on_done=log_usage,
    )
```

- **Fallback** ลอง upstream ถัดไปเมื่อตัวแรกเชื่อมต่อไม่ได้ ตอบ 5xx หรือไม่ส่งอะไรมาภายใน
  `first_byte_timeout` ตอนนั้นยังไม่มีอะไรถึง client การสลับจึงปลอดภัย ถ้าล่มทุกตัว client ได้ 502
- **เมื่อ client ปิดการเชื่อมต่อ** การเชื่อมต่อไป upstream ถูกปิดทันที upstream จึงหยุดสร้างคำตอบ
  (และหยุดเสียเงิน)
- **`idle_timeout`** (ไม่มีข้อมูลนานเท่านี้) และ **`timeout`** (ทั้ง stream) ทำให้ stream จบ
  upstream ที่พังกลางทางจะส่ง `error_tail` เป็นส่วนสุดท้าย ถ้าไม่ได้กำหนดไว้ การเชื่อมต่อจะถูกตัด
- **`on_done(stats, captured)`** ถูกเรียกครั้งเดียว พร้อมข้อมูล:
  - `outcome`: completed, client_gone, upstream_stalled, upstream_error, upstream_failed หรือ timeout
  - `upstream` (ลำดับ) และ `attempts`
  - `status`, `bytes`, `events` (จำนวน SSE event)
  - `matches`: จำนวนครั้งที่เจอ `count` เช่นจำนวน token ของ LLM
  - `first_byte_ms` และ `total_ms`

  `captured` คือ `capture` bytes แรกของคำตอบ ใช้เก็บคำตอบลง cache
- **ข้อจำกัด** ใช้ได้กับ `http://` ธรรมดาเท่านั้น (เครือข่ายภายใน, server โมเดลในเครื่อง, TLS sidecar)
  ถ้าเป็น API แบบ https ให้เรียกจาก Python (httpx) แล้วคืน `StreamingResponse`

## ผลการวัด

`examples/llmgateway` คือ LLM gateway เต็มรูปแบบ (API key, จำกัดการใช้, บันทึกการใช้, upstream สำรอง,
cache) บน veloapi และ FastAPI พร้อมทดสอบโหลดหลายพัน stream พร้อมกัน ดูตัวเลขได้ใน README ของ
ตัวอย่างนั้น
