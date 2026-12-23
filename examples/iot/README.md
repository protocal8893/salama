# IoT dashboard (WebSocket example)

[ภาษาไทย](#ภาษาไทย)

Simulated devices send sensor readings; the server keeps rolling averages per site, raises an
alert when a device gets too hot, and pushes live updates to dashboard viewers over WebSocket.
The same app runs on salama and on FastAPI (`routes.py` and `iot.py` are shared).

```
devices ──WS /ws/device or POST /api/ingest──▶ server ──WS /ws/dashboard──▶ viewers (browser)
                                               │ rolling sums per site (10 s window)
                                               │ alert when temp > 60 °C  ──▶ every viewer at once
                                               │ summary 4 times a second ──▶ every viewer
                                               └ optional: every reading to Postgres (executemany)
```

| file | |
|---|---|
| `iot.py` | parsing and checking readings, the `Aggregator` (thread-safe), the optional `Store` |
| `routes.py` | the API for both frameworks; broadcasting is the one part that differs (see below) |
| `app_salama.py`, `app_fastapi.py` | the two apps |
| `static/index.html` | the dashboard: live canvas charts, no CDN, reconnects by itself |
| `loadgen/` | `iotload`, a Rust load tool: devices, viewers, slow viewers, reconnect storms |
| `test_iot.py` | 48 checks (50 with Postgres): the logic, then the same checks against both apps |
| `run_bench.py` | the load tests below |

## Run it

```powershell
cd examples\iot
..\..\.venv\Scripts\python.exe app_salama.py            # http://127.0.0.1:8750/
..\..\.venv\Scripts\python.exe -m uvicorn app_fastapi:app --port 8751 --backlog 8192
cd loadgen; cargo build --release; cd ..
loadgen\target\release\iotload.exe --port 8750 --devices 500 --rate 2 --spike 0.005 --duration 120
```

Open the page while `iotload` runs: averages per site, readings per second, alerts with their
latency from the device to the browser.

Settings (environment): `IOT_SITES` (8), `IOT_WINDOW` (10 s), `IOT_TEMP_MAX` (60),
`IOT_TICK` (0.25 s), `IOT_VIEWER_QUEUE` (64), `IOT_DB` (a `postgresql://` URL: store every
reading), `IOT_DRIVER` (`rust` = `salama.Postgres`, `asyncpg`), `WORKERS` (salama).

Tests: `python test_iot.py` (both apps; with `IOT_TEST_DB=postgresql://...` also storage).

## Broadcasting: the part that differs

- **salama**: a viewer calls `ws.subscribe("dashboard")`; the server calls
  `salama.publish("dashboard", text)`. Rust frames the message once and puts it in every
  viewer's queue (64 messages; a viewer whose queue is full misses that message). With
  `WORKERS=4` it also reaches the viewers connected to the other worker processes, through the
  master process. Summaries carry the process id, and the page adds up the partial summaries
  of all processes.
- **FastAPI**: the usual pattern, a set of viewers, each with an `asyncio.Queue(64)` and a
  task that sends from it. One process only: with `--workers` each worker reaches only its own
  viewers (sharing needs Redis or similar), so FastAPI was measured with one process.

## Results

Measured on one laptop (i7-10510U, 4 cores / 8 threads, 16 GB, Windows 10): the server, the load
tool and the dashboard viewers all on the same machine, over loopback. Each run: 8 s ramp-up,
25 s in all. Readings are 1 per message unless noted. Setups: `salama-314` one process on
Python 3.14, `salama-314-w4` 4 worker processes, `salama-314t` one process on free-threaded 3.14t,
`fastapi-314(t)` uvicorn, one process (`--backlog 8192`). CPU is the server's process tree.

**Ingest** (10 viewers watching)

| setup | devices | connected | readings/s | CPU cores | RAM peak | per connection |
|---|---|---|---|---|---|---|
| salama-314 | 10,000 × 1/s | 10,000 | 10,009 | 1.09 | 189 MB | 16 KB |
| salama-314-w4 | 10,000 × 1/s | 10,000 | 10,005 | 1.00 | 308 MB | 16 KB |
| salama-314t | 10,000 × 1/s | 10,000 | 10,012 | 1.34 | 217 MB | 17 KB |
| fastapi-314 | 10,000 × 1/s | **181** | 181 | 0.05 | 76 MB | – |
| fastapi-314t | 10,000 × 1/s | **41** | 41 | 0.02 | 75 MB | – |
| salama-314 | 5,000 × 1/s | 5,000 | 4,999 | 0.55 | 112 MB | 16 KB |
| salama-314t | 5,000 × 1/s | 5,000 | 5,000 | 0.73 | 138 MB | 18 KB |
| fastapi-314 | 5,000 × 1/s | **73** | 73 | 0.01 | 66 MB | – |
| fastapi-314t | 5,000 × 1/s | **2,751** | 2,750 | 0.39 | 356 MB | 57 KB |
| salama-314 | 1,000 × 1/s | 1,000 | 1,001 | 0.11 | 49 MB | 17 KB |
| fastapi-314 | 1,000 × 1/s | 1,000 | 1,001 | 0.18 | 155 MB | 96 KB |
| salama-314 | 1,000 × 20/s | 1,000 | 20,017 | 1.30 | 51 MB | 18 KB |
| salama-314t | 1,000 × 20/s | 1,000 | 20,010 | 1.53 | 75 MB | 24 KB |
| fastapi-314 | 1,000 × 20/s | 1,000 (396 retries) | 15,404 | 0.80 | 147 MB | 89 KB |
| fastapi-314t | 1,000 × 20/s | 1,000 (399 retries) | 15,888 | 0.81 | 175 MB | 100 KB |
| salama-314 | 200 HTTP clients × 10 POST/s × 50 readings | 200 | 99,939 | 0.64 | 42 MB | |
| salama-314t | same | 199 | 99,392 | 1.18 | 66 MB | |
| fastapi-314 | same | 200 | 69,990 | 0.82 | 77 MB | |
| fastapi-314t | same | 200 | 51,131 | 0.81 | 91 MB | |

The load tool retries a failed connect 4 times (after 0.5, 1, 2, 4 s), as a device would.
**Why FastAPI connects so few on Windows:** under a burst of connects, one `accept()` fails with
`WinError 64` (the client gave up before it was accepted). asyncio's Windows event loop
(Proactor) then *closes the listening socket* ("Accept failed on a socket" in the log): the
process keeps running but refuses every new connection until restarted. This is asyncio on
Windows, not FastAPI; on Linux (uvloop or the selector loop) it does not happen. salama accepts
in Rust and logs and continues on such errors.

**Fan-out** (1,000 devices, alerts at ~10/s plus a summary 4 times a second to every viewer;
latency = from the device sending the reading to the viewer receiving the alert)

| setup | viewers | delivered | latency p50 / p99 | CPU cores | RAM peak | per connection |
|---|---|---|---|---|---|---|
| salama-314 | 1,000 | 100% | 15 / 156 ms | 0.28 | 66 MB | 17 KB |
| salama-314-w4 | 1,000 | 100% | 27 / 527 ms | 0.38 | 185 MB | 16 KB |
| salama-314t | 1,000 | 100% | 11 / 128 ms | 0.37 | 83 MB | 19 KB |
| fastapi-314 | 1,000 | 100% (922 connected) | 40 / 176 ms | 0.51 | 197 MB | 70 KB |
| fastapi-314t | 1,000 | 100% | 144 / 417 ms | 0.86 | 284 MB | 107 KB |
| salama-314 | 1,000 + 200 never reading | 100% | 14 / 98 ms | 0.31 | 69 MB | 17 KB |
| salama-314t | 1,000 + 200 never reading | 100% | 10 / 94 ms | 0.32 | 92 MB | 19 KB |
| fastapi-314 | 1,000 + 200 never reading | 100% | 176 / 487 ms | 0.85 | 277 MB | 101 KB |
| fastapi-314t | 1,000 + 200 never reading | 98.3% | 260 / 694 ms | 0.90 | 307 MB | 108 KB |
| salama-314 | 5,000 | 99.9% | 293 / 1,778 ms | 0.77 | 130 MB | 17 KB |
| salama-314-w4 | 5,000 | 97.2% | 811 / 6,236 ms | 1.18 | 250 MB | 16 KB |
| salama-314t | 5,000 | 100% | 293 / 1,580 ms | 0.95 | 157 MB | 18 KB |
| fastapi-314 | 5,000 | (280 connected) | | | | |
| fastapi-314t | 5,000 | 90% (2,024 connected) | 329 / 811 ms | 0.90 | 331 MB | 43 KB |

At 5,000 viewers (~70,000 WebSocket messages a second) the salama server used under one core,
yet the machine as a whole was 50–87% busy, mostly in the kernel (Windows' loopback TCP for
6,000 sockets on both ends): that, not the server, is what made the latency grow. A separate
client machine, or Linux, would be needed to find salama's own limit.
Slow viewers: the 200 that never read did not slow the others down. Within 25 s the operating
system's socket buffers absorbed what they did not read, so nothing had to be dropped yet; the
drop / close / wait behaviour itself is covered by the tests.
With 4 workers each process publishes its own partial summary (hence ~15 summaries/s per
viewer) and alerts reach the other workers' viewers through the master process: more latency
than one process. On Python 3.14t one process uses all cores, so workers are not needed there.

**Reconnect storm** (5,000 devices + 2,000 viewers; at 15 s half of all connections are cut
without a close frame and reconnect at once)

| setup | cut | reconnected | failed | reconnect p50 / p99 |
|---|---|---|---|---|
| salama-314 | 3,500 | 3,500 | 0 | 1.8 / 4.6 s |
| salama-314-w4 | 3,500 | 3,500 | 0 | 0.8 / 1.9 s |
| salama-314t | 3,500 | 3,500 | 0 | 1.7 / 7.6 s |
| fastapi-314 | 176 (only 196 devices had connected) | 0 | 176 | – |
| fastapi-314t | 1,385 | 1,010 | 375 | 11.7 / 17.3 s |

**Storing every reading in Postgres** (1,000 devices × 10/s; one executemany per second)

| setup | readings/s | rows written | lost |
|---|---|---|---|
| salama-314 (`salama.Postgres`) | 10,003 | 210,625 | 0 |
| salama-314t | 9,992 | 210,254 | 0 |
| fastapi-314 (asyncpg) | 8,006 (284 connect retries) | 168,315 | 0 |
| fastapi-314t | 8,841 | 184,156 | 0 |

Windows limits to keep in mind: about 16,000 ephemeral ports per source address (the load tool
spreads its connections over 127.0.0.1–127.0.0.8), closed connections stay in TIME_WAIT for
about 2 minutes (`run_bench.py` waits for them), and uvicorn with `--workers` on Windows uses
`select()`, which handles at most 512 sockets per process.

## ภาษาไทย

อุปกรณ์จำลองส่งค่าจากเซนเซอร์มา server คำนวณค่าเฉลี่ยย้อนหลังรายไซต์ แจ้งเตือนเมื่ออุปกรณ์ร้อนเกิน
และส่งข้อมูลสดให้ผู้ดู dashboard ทาง WebSocket แอปเดียวกันรันทั้งบน salama และ FastAPI
(`routes.py` กับ `iot.py` ใช้ร่วมกัน)

| ไฟล์ | |
|---|---|
| `iot.py` | อ่านและตรวจค่าที่ส่งมา, `Aggregator` (ใช้จากหลายเธรดได้), `Store` (ไม่บังคับ) |
| `routes.py` | API ของทั้งสอง framework มีแค่ส่วน broadcast ที่ต่างกัน |
| `app_salama.py`, `app_fastapi.py` | แอปทั้งสอง |
| `static/index.html` | หน้า dashboard: กราฟสดด้วย canvas ไม่ใช้ CDN และต่อใหม่เองเมื่อหลุด |
| `loadgen/` | `iotload` เครื่องมือโหลดเขียนด้วย Rust: อุปกรณ์, ผู้ดู, ผู้ดูที่อ่านช้า, หลุดพร้อมกัน |
| `test_iot.py` | 48 ข้อ (50 ข้อเมื่อมี Postgres): ทดสอบ logic แล้วทดสอบชุดเดียวกันกับทั้งสองแอป |
| `run_bench.py` | ทดสอบโหลดตามตารางด้านล่าง |

วิธีรันอยู่ในส่วนภาษาอังกฤษด้านบน เปิดหน้าเว็บระหว่างที่ `iotload` ทำงาน จะเห็นค่าเฉลี่ยรายไซต์
จำนวนค่าที่รับต่อวินาที และการแจ้งเตือนพร้อมเวลาที่ใช้จากอุปกรณ์ถึง browser

การ broadcast:
- **salama**: ผู้ดูเรียก `ws.subscribe("dashboard")` แล้ว server เรียก `salama.publish(...)`
  Rust สร้าง frame ครั้งเดียวแล้วใส่คิวของผู้ดูทุกคน (คิวละ 64 ข้อความ ใครคิวเต็มจะพลาดข้อความนั้น)
  เมื่อใช้ `WORKERS=4` ข้อความไปถึงผู้ดูที่ต่ออยู่กับ worker อื่นด้วยผ่าน process หลัก
  และหน้าเว็บรวมสรุปย่อยจากทุก process เอง
- **FastAPI**: แบบที่นิยมใช้ คือเก็บ set ของผู้ดู แต่ละคนมี `asyncio.Queue(64)` และ task ส่งของตัวเอง
  ใช้ได้ process เดียว ถ้าใช้ `--workers` แต่ละ worker จะส่งถึงแค่ผู้ดูของตัวเอง (ต้องมี Redis
  หรือคล้ายกัน) จึงวัด FastAPI แบบ process เดียว

### ผลการทดสอบ

วัดบนโน้ตบุ๊กเครื่องเดียว (i7-10510U, 4 คอร์ / 8 เธรด, RAM 16 GB, Windows 10) server, เครื่องมือโหลด
และผู้ดูอยู่บนเครื่องเดียวกันผ่าน loopback แต่ละรอบ ramp-up 8 วินาที รวม 25 วินาที ตารางเต็มอยู่ใน
ส่วนภาษาอังกฤษด้านบน สรุปสำคัญ:

- **รับข้อมูล:** salama รับอุปกรณ์ 10,000 ตัว (ตัวละ 1 ค่า/วินาที) ได้ครบ ใช้ CPU ~1–1.3 core และ
  ~16–17 KB ต่อ connection รับได้ 20,000 ค่า/วินาทีจาก 1,000 อุปกรณ์ที่ ~1.3–1.5 core และ ~100,000
  ค่า/วินาทีผ่าน HTTP batch ส่วน FastAPI ได้ 15,400–15,900 และ 51,000–70,000 ตามลำดับ และใช้หน่วยความจำ
  ~90–100 KB ต่อ connection
- **FastAPI บน Windows ต่อได้น้อยมากเมื่อมีการเชื่อมต่อเข้ามาพร้อมกันเยอะ** (อุปกรณ์ 5,000–10,000 ตัว
  ต่อได้แค่ 41–2,751 ตัว) สาเหตุยืนยันจาก log แล้ว: เมื่อ `accept()` ล้มเหลวครั้งเดียวด้วย `WinError 64`
  event loop ของ asyncio บน Windows (Proactor) จะ*ปิด socket ที่รับการเชื่อมต่อทิ้ง* process ยังรันอยู่แต่
  ปฏิเสธทุกการเชื่อมต่อใหม่จนกว่าจะ restart เป็นปัญหาของ asyncio บน Windows ไม่ใช่ FastAPI บน Linux
  ไม่เกิด salama รับการเชื่อมต่อใน Rust และทำงานต่อเมื่อเจอ error แบบนี้
- **กระจายข้อมูล:** ผู้ดู 1,000 คน salama ส่ง alert ถึงทุกคน ความหน่วง p50 11–15 ms (FastAPI 40–144 ms)
  ใช้ CPU 0.3–0.4 core (FastAPI 0.5–0.9) มีผู้ดูที่ไม่อ่านเลย 200 คนก็ไม่ทำให้คนอื่นช้าลง
  (FastAPI ช้าลงเป็น 176–260 ms)
- **ผู้ดู 5,000 คน** (~70,000 ข้อความ/วินาที): salama ส่งถึง 99.9–100% แต่ความหน่วง p50 ~290 ms
  โดย server ใช้ CPU ไม่ถึง 1 core ขณะที่เครื่องทั้งเครื่องใช้ CPU 50–87% ส่วนใหญ่เป็นงาน kernel
  (TCP loopback ของ Windows สำหรับ socket ~12,000 ตัวทั้งสองฝั่ง) จึงเป็นขีดจำกัดของการวัดบนเครื่องเดียว
  ไม่ใช่ของ salama ถ้าจะหาขีดจำกัดจริงต้องใช้เครื่อง client แยก หรือ Linux
- **หลายเครื่องพร้อมกันหลุด** (5,000 อุปกรณ์ + 2,000 ผู้ดู ตัดครึ่งหนึ่งพร้อมกันแล้วต่อใหม่ทันที):
  salama ต่อกลับครบ 3,500/3,500 ทุกแบบ (p50 0.8–1.8 วินาที) FastAPI ต่อกลับไม่ได้หรือได้บางส่วน
- **workers=4:** ใช้ได้และ alert ไปถึงผู้ดูทุก worker ผ่าน process หลัก แต่ความหน่วงมากกว่า process
  เดียว บน 3.14t process เดียวใช้ทุกคอร์อยู่แล้วจึงไม่ต้องใช้ workers
- **เก็บทุกค่าลง Postgres** (executemany ทุกวินาที): salama 10,000 ค่า/วินาที ไม่หายเลย, FastAPI +
  asyncpg 8,000–8,800 (ส่วนหนึ่งเพราะอุปกรณ์ต่อได้ช้าจากปัญหา accept ข้างบน)

ข้อจำกัดของ Windows: port ชั่วคราวราว 16,000 ต่อ source address (เครื่องมือโหลดจึงกระจายไปที่
127.0.0.1–127.0.0.8), connection ที่ปิดแล้วค้างใน TIME_WAIT ~2 นาที (`run_bench.py` รอให้หมดก่อน)
และ uvicorn แบบ `--workers` บน Windows ใช้ `select()` ซึ่งรับได้ไม่เกิน 512 socket ต่อ process
