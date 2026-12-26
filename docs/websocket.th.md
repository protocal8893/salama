# WebSocket ด้วย salama

[English](websocket.md)

API เหมือน `WebSocket` ของ FastAPI (Starlette) แต่ตัว socket ทำงานใน Rust ทั้งหมด ได้แก่ frame,
masking, ping, การปิดการเชื่อมต่อ, จำกัดขนาด, คิวส่ง และการกระจายข้อความ (broadcast)
ส่วน Python รันแค่ handler ของคุณ

```python
from salama import Salama, WebSocket, WebSocketDisconnect

app = Salama()

@app.websocket("/ws/echo")
async def echo(ws: WebSocket):
    await ws.accept()
    try:
        while True:
            text = await ws.receive_text()
            await ws.send_text(f"คุณพิมพ์ว่า: {text}")
    except WebSocketDisconnect as e:
        print("ออกไปด้วย code", e.code)
```

handler ต้องเป็น `async def` และมีพารามิเตอร์ชนิด `WebSocket` พารามิเตอร์ path / query / header
ใช้ได้เหมือน route อื่น และ Rust ตรวจให้ก่อน handler รัน (ถ้าผิดจะได้ HTTP 422 แทนการ upgrade)
`Depends` ใช้ได้ ส่วน middleware แบบ `(request, call_next)` ไม่รันกับ route WebSocket มีแต่ ASGI middleware ที่รัน

## ออบเจกต์ WebSocket

| | |
|---|---|
| `await ws.accept(subprotocol=None)` | ตอบรับการ upgrade (101) ก่อนเรียก จะยังไม่มีอะไรส่งออกไป |
| `await ws.receive_text()` / `receive_bytes()` / `receive_json()` | ข้อความถัดไป ถ้า client ออกไปแล้วจะได้ `WebSocketDisconnect(code, reason)` |
| `await ws.receive()` | `{"type": "websocket.receive", "text" หรือ "bytes": ...}` หรือ `{"type": "websocket.disconnect", "code": ...}` |
| `async for m in ws.iter_text()` (`iter_bytes`, `iter_json`) | วนรับข้อความจนกว่า client จะออก แล้ว loop ก็จบเอง |
| `await ws.send_text(s)` / `send_bytes(b)` / `send_json(obj)` | ใส่ข้อความลงคิวส่ง (ดูหัวข้อ "client ช้า") |
| `await ws.close(code=1000, reason="")` | ปิด ถ้าเรียกก่อน `accept()` คือปฏิเสธ (client ได้ HTTP 403) |
| `ws.subscribe(topic)` / `ws.unsubscribe(topic)` | รับข้อความที่ publish มาที่ `topic` |
| `ws.publish(topic, data, include_self=False)` | ส่งให้ผู้ subscribe คนอื่นใน topic |
| `ws.headers`, `ws.query_params`, `ws.path_params`, `ws.url_path`, `ws.id`, `ws.dropped` | |

สิ่งที่เกิดขึ้นเองโดยไม่ต้องเขียน:

- handler จบหรือ error โดยยังไม่ `accept()`: client ได้ HTTP 403
- handler จบหลัง `accept()`: ปิดด้วย code 1000 ถ้า raise exception จะปิดด้วย 1011 (และพิมพ์
  traceback) ส่วน `WebSocketDisconnect` ที่หลุดออกจาก handler ไม่นับเป็น error
- ping จาก client ถูกตอบให้อัตโนมัติ, close จาก client ถูกตอบและทำให้การรับข้อความจบ
- frame ที่ผิดจะถูกปิดด้วย code ที่ถูกต้อง: ไม่ mask หรือรูปแบบผิด 1002, ข้อความ text ที่ไม่ใช่
  UTF-8 1007, ข้อความใหญ่เกิน `max_message` 1009

## ตัวเลือกของ route

```python
@app.websocket("/ws/feed", max_message=1 << 20, queue=256, slow="drop",
               ping_interval=20, idle_timeout=60, origins=None, inbox=64)
```

| ตัวเลือก | ค่าเริ่มต้น | |
|---|---|---|
| `max_message` | 1 MiB | ข้อความที่ใหญ่กว่านี้ (นับรวมกรณีแบ่งเป็นหลาย fragment) จะถูกปิดด้วย 1009 |
| `queue` | 256 | จำนวนข้อความขาออกที่รอส่งให้ client คนนี้ได้ |
| `slow` | `"drop"` | ทำอะไรเมื่อ `queue` เต็ม ดูด้านล่าง |
| `ping_interval` | 20 วินาที | Rust ส่ง ping ทุกช่วงนี้ (0 = ไม่ส่ง) |
| `idle_timeout` | 60 วินาที | ปิด (1001) ถ้าไม่ได้รับอะไรจาก client เลย (ทั้งข้อมูลและ pong) นานเท่านี้ (0 = ไม่ปิด) |
| `origins` | `None` (รับทุกที่) | header `Origin` ที่อนุญาต เช่น `["https://example.com"]` ที่อื่นได้ HTTP 403 ควรตั้งเมื่อ browser ส่ง cookie มาที่ endpoint นี้ (กัน cross-site WebSocket hijacking) |
| `inbox` | 64 | ข้อความขาเข้าที่รอ handler อ่าน ถ้าเต็ม Rust จะหยุดอ่าน socket client ที่ส่งเร็วกว่า handler อ่านจึงถูก TCP ชะลอแทนที่จะกินหน่วยความจำ |

จำนวน WebSocket ที่เปิดพร้อมกันถูกจำกัดด้วย `Salama(max_connections=...)` (ค่าเริ่มต้น 10,000)
นับแยกจาก connection HTTP ถ้าเกินจะได้ HTTP 503 ส่วน `salama.websocket_stats()` บอกจำนวน
`open`, `accepted` และ `dropped` ของ process นี้

## client ช้า

client ที่เน็ตไม่ดีอ่านได้ช้ากว่าที่เราส่ง แต่ละ connection มีคิว `queue` ข้อความ เมื่อคิวเต็ม:

- `slow="drop"` (ค่าเริ่มต้น): ทิ้งข้อความใหม่และนับไว้ (`ws.dropped`) เหมาะกับข้อมูลสด ที่ค่าใหม่
  มาแทนค่าที่หายไปอยู่แล้ว `send_*()` ไม่รอ
- `slow="close"`: ตัด client ด้วย 1008 ("too slow") และ `send_*()` จะ raise
  `WebSocketDisconnect(1008)` เหมาะเมื่อ client ห้ามพลาดข้อความ และโหลดใหม่ได้
- `slow="wait"`: `send_*()` รอจนมีที่ว่าง (backpressure) ไม่มีอะไรหาย แต่ handler จะทำงานตาม
  ความเร็วของ client

`publish()` ไม่รอเสมอ: ผู้ subscribe ที่คิวเต็มจะพลาดข้อความนั้น (ถ้าตั้ง `"close"` จะถูกตัด)

## กระจายข้อความ: publish / subscribe

```python
import salama

@app.websocket("/ws/room/{room}")
async def chat(ws: WebSocket, room: str):
    await ws.accept()
    ws.subscribe(room)
    async for text in ws.iter_text():
        ws.publish(room, text)              # ส่งให้ทุกคนในห้องยกเว้นตัวเอง

@app.post("/rooms/{room}/announce")
def announce(room: str, text: str) -> dict:
    return {"sent": salama.publish(room, text)}   # เรียกจาก route, thread หรือ task ไหนก็ได้
```

`salama.publish(topic, data)` รับ `str`, `bytes` หรืออะไรก็ได้ที่เป็น JSON ได้ frame ถูกสร้างครั้ง
เดียวแล้วใส่คิวของผู้ subscribe ทุกคนใน Rust โดยไม่ถือ GIL เรียก Python ครั้งเดียวถึง client
นับพัน connection ที่ปิดแล้วจะออกจาก topic เอง และ `salama.topics()` บอกจำนวนผู้ subscribe
ต่อ topic

เมื่อใช้ `app.run(workers=N)` การ `publish()` จะไปถึงผู้ subscribe ใน worker process อื่นด้วย
โดยส่งผ่าน process หลักแบบเดียวกับการล้าง cache (เครื่องเดียวไม่ต้องใช้ Redis) ถ้าหลายเครื่อง
ต้องมี broker ของตัวเอง (Redis pub/sub, NATS, Postgres LISTEN/NOTIFY) แล้วให้ตัวที่ฟังอยู่
เรียก `salama.publish()`

## ย้ายมาจาก FastAPI

โค้ดใน handler เหมือนเดิม: `accept`, `receive_*`, `send_*`, `iter_*`, `close`,
`WebSocketDisconnect` ที่ต่างคือ:

- การ broadcast: ใน FastAPI ต้องเก็บ set ของ connection แล้ววนส่งเอง (ใน Python, `await send`
  ทีละ client) ที่นี่ใช้ `subscribe` + `publish` แล้วการวนอยู่ใน Rust
- keepalive, idle timeout, จำกัดขนาด, นโยบาย client ช้า และตรวจ origin เป็นตัวเลือกของ route
  แทนการตั้งค่า server หรือเขียนโค้ดเอง
- ยังไม่มี `ws.state`, `ws.client`, `ws.cookies` และ `ws.scope`

## ตัวอย่างและผลวัด

`examples/iot` คือ dashboard สด: อุปกรณ์จำลองส่งค่าทาง WebSocket หรือ HTTP, server คำนวณค่าเฉลี่ย
ย้อนหลังและแจ้งเตือน, ผู้ดูดูผ่าน browser แอปเดียวกันรันบน FastAPI ไว้เทียบ ดูผลทดสอบโหลด
(จำนวนอุปกรณ์, ผู้ดู, ความหน่วงการกระจาย, client ช้า, การหลุดพร้อมกัน) ใน README ของตัวอย่าง
