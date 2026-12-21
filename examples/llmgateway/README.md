# LLM gateway: thousands of streamed answers at once

[ภาษาไทย](#ภาษาไทย)

A gateway in front of LLM APIs, built once and run on veloapi and on FastAPI (`routes.py` and
`gateway.py` are shared). A client asks a question and the gateway forwards it to an upstream
LLM, then streams the answer back token by token. Each answer is a connection held open for
30–60 s, so the test is thousands of them at once.

- `POST /v1/chat/completions` is OpenAI-compatible: `"stream": true` answers with server-sent
  events, and without it the answer comes as JSON.
- `POST /chat` takes `{"message": "..."}` and streams the answer as plain text.
- **API keys.** Clients send `Authorization: Bearer <key>`. Each key has a request rate (token
  bucket) and a maximum number of open streams (`GW_KEYS`).
- **Usage.** Tokens are counted per key (`GET /v1/usage`), and `GW_USAGE_LOG` writes one JSON
  line per request.
- **Fallback.** The next upstream is tried when one is down, answers 5xx, or does not start
  answering in time. This happens before anything reaches the client.
- **The client hangs up.** The upstream request is closed at once, so the LLM stops generating.
- **Upstream stalls.** After `GW_IDLE` seconds the stream ends with an error event, and the
  key's slot is freed.
- **Cache.** With `GW_CACHE=1`, an identical request is answered from memory and streamed,
  without calling the upstream.
- **Two relay modes on veloapi:**
  - `GW_MODE=python` relays with httpx in Python, the same code as the FastAPI app.
  - `GW_MODE=rust` uses `veloapi.ProxyStream`: Rust relays the tokens and Python runs once per
    request.

No real AI API is called. `bench/` holds a mock LLM (Rust, `mockllm`) with configurable time
to first token, tokens per second, length, error rate and stall rate, plus a load generator
(`streamload`). To use a real provider set `LLM_UPSTREAMS=https://...` and `LLM_API_KEY=...`
with `GW_MODE=python`. That path is written but was not tested here.

```
cd bench && cargo build --release          # mockllm + streamload
python test_llmgateway.py                  # 51 checks: veloapi (both modes) and FastAPI
python run_bench.py                        # the load test below (about 2 hours)
```

## Results

The test ran on a 4-core / 8-thread laptop (i7-10510U, Windows 10). The mock LLM sent 1,000
tokens at 25 tokens/s after 300 ms, so each stream lasted 40 s. Connections opened at 500 a
second. The load generator and the mock ran on the same machine.

"direct" means the clients talked to the mock with no gateway in between. TTFT is the time to
the first token, so the gateway adds whatever is above direct.

### 1,000 streams (25,000 tokens/s through the gateway)

| setup | completed | TTFT p50 / p99 | CPU | RAM / stream |
|---|---|---|---|---|
| direct (mock only) | 100% | 316 / 416 ms | 0.2 cores | |
| **veloapi Rust relay, 3.14** | **100%** | **356 / 1,026 ms** | **0.97** | **46 KB** |
| **veloapi Rust relay, 3.14t** | **100%** | **356 / 593 ms** | 1.18 | 65 KB |
| veloapi Python relay, 3.14 | 100% | 4,739 / 5,765 ms | 1.05 (one core, full) | 142 KB |
| veloapi Python relay, 3.14, 4 workers | 100% | 1,519 / 2,249 ms | 3.34 | 154 KB |
| veloapi Python relay, 3.14t | 100% | 3,895 / 5,544 ms | 3.88 | 193 KB |
| FastAPI, 3.14 | 37% (631 refused) | 7,890 / 28,786 ms | 0.80 | 75 KB |
| FastAPI, 3.14t | 41% (593 refused) | 4,213 / 22,750 ms | 0.87 | 80 KB |

FastAPI with 4 workers cannot hold this many on Windows: uvicorn's worker mode uses
`select()`, which is limited to 512 sockets per process. At 400 streams it completed all of
them, with TTFT 811 / 2,080 ms on 2.5 cores.

### 3,000 and 5,000 streams

| setup | 3,000: completed, TTFT p50 | 5,000: completed, TTFT p50 |
|---|---|---|
| direct (mock only) | 100%, 400 ms | 99.96%, 811 ms |
| **veloapi Rust relay, 3.14** | **100%, 1,249 ms** | 92%, 1,110 ms |
| **veloapi Rust relay, 3.14t** | **99.9%, 667 ms** | **96%, 1,201 ms** |
| veloapi Python relay, 3.14, 4 workers | 88%, 7.9 s | 94%, 12.6 s |
| veloapi Python relay, 3.14t | 97%, 10 s | 87%, 27.7 s |
| FastAPI, 3.14 / 3.14t | 17% / 18% (the rest refused) | 10% / 11% |

At 5,000 streams the laptop itself is the limit: the mock alone already shows 811 ms TTFT
with a few failed connections. That load is 10,000 open sockets plus the load generator's work.

### When clients leave and upstreams stall

| | veloapi Rust relay (3.14t) | veloapi Python relay (3.14t) | FastAPI (3.14t) |
|---|---|---|---|
| 3,000 streams, half hang up after ~5 s: upstream requests stopped | **1,502 of 1,502, at once** | 83 of 1,502: the overloaded relay noticed after the LLM had finished | 237 of 237 accepted (2,521 refused) |
| 1,000 streams, 20% of upstreams stall: cut after 5 s | 196 of 196, error event sent, 0 slots left open | all cut, 0 slots left open | all cut (but 598 refused) |

### What this shows

1. **Tokens relayed in Rust cost little.** `ProxyStream` relayed 25,000 tokens/s across 1,000
   streams on about one core and added 40 ms at p50. Python runs once per request, for the
   key check, the limits and the usage record.
2. **Relaying in Python costs about the same in both frameworks.** One Python core relays
   roughly 10,000 tokens/s with httpx, so about 400 streams at 25 tokens/s. Past that, answers
   queue up: TTFT grows to seconds and tokens arrive in bursts.
   - veloapi still accepts and finishes every stream, because Rust accepts the connections.
   - uvicorn on Windows refuses new connections once its event loop is busy: the accept queue
     fills.
   - veloapi's Python relay moves chunks cheaply. It coalesces chunks the generator makes
     back to back, reaching 1.2M chunks/s against uvicorn's 0.2M. The httpx read loop is
     what limits it.
3. **On 3.14t one process uses every core.** The Rust relay's tail latency was lower on 3.14t
   than on 3.14 (p99 593 ms against 1,026 ms at 1,000 streams).
4. **Hang-ups only save money if they are noticed.** An overloaded Python relay finds out
   late, after the upstream has finished and been paid for. The Rust relay notices at once.

---

## ภาษาไทย

gateway ที่อยู่หน้า LLM API เขียนครั้งเดียวแล้วรันได้ทั้งบน veloapi และ FastAPI (ใช้ `routes.py` กับ
`gateway.py` ร่วมกัน) client ส่งคำถามมา gateway ส่งต่อให้ LLM ปลายทาง แล้วส่งคำตอบกลับทีละ token
คำตอบหนึ่งคือการเชื่อมต่อที่เปิดค้างไว้ 30–60 วินาที การทดสอบจึงเป็นการเปิดพร้อมกันหลายพันการเชื่อมต่อ

- `POST /v1/chat/completions` ใช้รูปแบบเดียวกับ OpenAI: ถ้า `"stream": true` จะตอบเป็น server-sent
  events ถ้าไม่ใช่จะตอบเป็น JSON
- `POST /chat` รับ `{"message": "..."}` แล้วส่งคำตอบกลับเป็นข้อความธรรมดาแบบ stream
- **API key** client ส่ง `Authorization: Bearer <key>` แต่ละ key มีอัตรา request (token bucket) และ
  จำนวน stream ที่เปิดพร้อมกันได้สูงสุด (`GW_KEYS`)
- **การใช้งาน** นับ token แยกตาม key (`GET /v1/usage`) และ `GW_USAGE_LOG` เขียน JSON หนึ่งบรรทัดต่อ
  request
- **upstream สำรอง** ลองตัวถัดไปเมื่อตัวแรกล่ม ตอบ 5xx หรือไม่เริ่มตอบภายในเวลาที่กำหนด ทั้งหมดนี้เกิด
  ก่อนมีอะไรถึง client
- **เมื่อ client ปิดการเชื่อมต่อ** request ไป upstream ถูกปิดทันที LLM จึงหยุดสร้างคำตอบ
- **upstream ค้าง** ครบ `GW_IDLE` วินาที stream จบพร้อม error event และคืนโควตาของ key
- **cache** เมื่อตั้ง `GW_CACHE=1` คำถามที่เหมือนเดิมทุกประการจะได้คำตอบจากหน่วยความจำแบบ stream
  โดยไม่เรียก upstream
- **บน veloapi ส่งต่อได้ 2 แบบ:**
  - `GW_MODE=python` ส่งต่อด้วย httpx ใน Python ซึ่งเป็นโค้ดเดียวกับฝั่ง FastAPI
  - `GW_MODE=rust` ใช้ `veloapi.ProxyStream`: Rust ส่งต่อ token และ Python ทำงานครั้งเดียวต่อ request

ไม่มีการเรียก AI จริง ใน `bench/` มี LLM จำลอง (Rust, `mockllm`) ที่ตั้งค่าได้ทั้งเวลาถึง token แรก,
token ต่อวินาที, ความยาว, อัตรา error และอัตราการค้าง และมีตัวยิงโหลด (`streamload`) ถ้าจะใช้ผู้ให้บริการ
จริง ให้ตั้ง `LLM_UPSTREAMS=https://...` และ `LLM_API_KEY=...` คู่กับ `GW_MODE=python` ส่วนนี้เขียนไว้แล้ว
แต่ยังไม่ได้ทดสอบ

### ผลการวัด

วัดบนโน้ตบุ๊ก 4 core / 8 thread (i7-10510U, Windows 10) LLM จำลองส่ง 1,000 token ด้วยความเร็ว
25 token/วินาที หลังรอ 300 ms แต่ละ stream จึงยาว 40 วินาที เปิดการเชื่อมต่อใหม่ 500 ต่อวินาที
ตัวยิงโหลดและ LLM จำลองรันอยู่บนเครื่องเดียวกัน

"direct" คือ client คุยกับ LLM จำลองตรงๆ โดยไม่มี gateway คั่น TTFT คือเวลาถึง token แรก ส่วนที่เกิน
direct จึงเป็นเวลาที่ gateway เพิ่มเข้ามา

**1,000 stream (gateway ส่งต่อ 25,000 token/วินาที)**

| แบบ | ครบ | TTFT p50 / p99 | CPU | RAM ต่อ stream |
|---|---|---|---|---|
| direct (LLM จำลองอย่างเดียว) | 100% | 316 / 416 ms | 0.2 core | |
| **veloapi ส่งต่อด้วย Rust, 3.14** | **100%** | **356 / 1,026 ms** | **0.97** | **46 KB** |
| **veloapi ส่งต่อด้วย Rust, 3.14t** | **100%** | **356 / 593 ms** | 1.18 | 65 KB |
| veloapi ส่งต่อด้วย Python, 3.14 | 100% | 4,739 / 5,765 ms | 1.05 (เต็ม 1 core) | 142 KB |
| veloapi ส่งต่อด้วย Python, 3.14, 4 worker | 100% | 1,519 / 2,249 ms | 3.34 | 154 KB |
| veloapi ส่งต่อด้วย Python, 3.14t | 100% | 3,895 / 5,544 ms | 3.88 | 193 KB |
| FastAPI, 3.14 | 37% (ถูกปฏิเสธ 631) | 7,890 / 28,786 ms | 0.80 | 75 KB |
| FastAPI, 3.14t | 41% (ถูกปฏิเสธ 593) | 4,213 / 22,750 ms | 0.87 | 80 KB |

FastAPI แบบ 4 worker รับจำนวนนี้ไม่ได้บน Windows เพราะโหมด worker ของ uvicorn ใช้ `select()` ซึ่งรับได้
ไม่เกิน 512 socket ต่อ process ที่ 400 stream ทำครบทั้งหมด TTFT 811 / 2,080 ms ใช้ CPU 2.5 core

**3,000 และ 5,000 stream**

| แบบ | 3,000: ครบ, TTFT p50 | 5,000: ครบ, TTFT p50 |
|---|---|---|
| direct (LLM จำลองอย่างเดียว) | 100%, 400 ms | 99.96%, 811 ms |
| **veloapi ส่งต่อด้วย Rust, 3.14** | **100%, 1,249 ms** | 92%, 1,110 ms |
| **veloapi ส่งต่อด้วย Rust, 3.14t** | **99.9%, 667 ms** | **96%, 1,201 ms** |
| veloapi ส่งต่อด้วย Python, 3.14, 4 worker | 88%, 7.9 วินาที | 94%, 12.6 วินาที |
| veloapi ส่งต่อด้วย Python, 3.14t | 97%, 10 วินาที | 87%, 27.7 วินาที |
| FastAPI, 3.14 / 3.14t | 17% / 18% (ที่เหลือถูกปฏิเสธ) | 10% / 11% |

ที่ 5,000 stream ตัวโน้ตบุ๊กเองเป็นคอขวด: LLM จำลองอย่างเดียวก็มี TTFT 811 ms และมีการเชื่อมต่อที่
ล้มเหลวอยู่บ้างแล้ว โหลดระดับนี้คือ socket ที่เปิดอยู่ 10,000 ตัว บวกกับงานของตัวยิงโหลด

**เมื่อ client ปิดการเชื่อมต่อ และเมื่อ upstream ค้าง**

| | veloapi ส่งต่อด้วย Rust (3.14t) | veloapi ส่งต่อด้วย Python (3.14t) | FastAPI (3.14t) |
|---|---|---|---|
| 3,000 stream ครึ่งหนึ่งปิดหลังราว 5 วินาที: หยุด request ไป upstream ได้ | **1,502 จาก 1,502 ทันที** | 83 จาก 1,502 (โหลดเกินจึงรู้ตัวหลัง LLM ตอบจบแล้ว) | 237 จาก 237 ที่รับไว้ (ปฏิเสธ 2,521) |
| 1,000 stream upstream ค้าง 20%: ตัดหลัง 5 วินาที | 196 จาก 196 ส่ง error event, ไม่มีโควตาค้าง | ตัดครบ ไม่มีโควตาค้าง | ตัดครบ (แต่ปฏิเสธ 598) |

**สรุป**

1. **ส่งต่อ token ด้วย Rust ใช้ทรัพยากรน้อย** `ProxyStream` ส่งต่อ 25,000 token/วินาทีจาก 1,000 stream
   โดยใช้ราว 1 core และเพิ่มเวลาแค่ 40 ms ที่ p50 Python ทำงานครั้งเดียวต่อ request คือตรวจ key, จำกัด
   การใช้ และบันทึกการใช้งาน
2. **ส่งต่อด้วย Python มีต้นทุนพอๆ กันทั้งสองเฟรมเวิร์ก** Python 1 core ส่งต่อด้วย httpx ได้ราว 10,000
   token/วินาที คือประมาณ 400 stream ที่ 25 token/วินาที เกินนั้นคำตอบจะเริ่มต่อคิว TTFT ขึ้นไปเป็นวินาที
   และ token มาเป็นก้อน
   - veloapi ยังรับและส่งทุก stream จนจบ เพราะ Rust เป็นคนรับการเชื่อมต่อ
   - uvicorn บน Windows ปฏิเสธการเชื่อมต่อใหม่เมื่อ event loop ยุ่ง เพราะคิวรับการเชื่อมต่อเต็ม
   - การส่งต่อด้วย Python ของ veloapi ส่ง chunk ได้ถูก เพราะรวม chunk ที่ generator สร้างติดๆ กัน
     ได้ 1.2 ล้าน chunk/วินาที เทียบกับ uvicorn 0.2 ล้าน ตัวที่จำกัดความเร็วคือลูปอ่านของ httpx
3. **บน 3.14t process เดียวใช้ทุก core** ความหน่วงช่วงท้ายของการส่งต่อด้วย Rust ต่ำกว่าบน 3.14
   (p99 593 ms เทียบกับ 1,026 ms ที่ 1,000 stream)
4. **การปิดการเชื่อมต่อช่วยประหยัดเงินได้ก็ต่อเมื่อรู้ตัวทัน** การส่งต่อด้วย Python ที่โหลดเกินจะรู้ตัวช้า
   ซึ่งตอนนั้น upstream ตอบจบและคิดเงินไปแล้ว ส่วนการส่งต่อด้วย Rust รู้ทันที
