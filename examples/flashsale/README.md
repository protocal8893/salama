# Flash sale: thousands of buyers, a few items, no mistakes

[ภาษาไทย](#ภาษาไทย)

A shop where 1,000 items go on sale at a set time and tens of thousands of people press "buy" at
the same moment. It has to be exactly right: never sell more than the stock, never charge anyone
twice, one item per person, and a payment that fails or times out gives the item back.

The same routes run on veloapi (Rust Postgres driver) and on FastAPI + asyncpg.

## API

| | |
|---|---|
| `GET /api/products/{id}` | product, stock left, state (upcoming / live / sold_out); veloapi caches it 1 s |
| `POST /api/products/{id}/buy` | headers `X-User-Id`, `Idempotency-Key`; 201 paid, 200 same request again, 202 still paying, 402 payment failed, 409 `sold_out` / `already_bought` / `not_started`, 503 `busy` (serializable only) |
| `GET /api/orders/{id}` | the buyer's own order |
| `POST /api/admin/reset` | new sale (stock, price, start time); `X-Admin-Token` |
| `GET /api/admin/check/{id}` | the invariants, checked in SQL |
| `POST /api/admin/reconcile` | settles orders left half-done by a crash |

`X-User-Id` stands in for a logged-in user.

## How it stays correct

A buy is three steps (`shop.py`):

1. **Reserve**, one short transaction: take one item and create a `pending` order.
2. **Pay** the (mock) payment provider, outside any transaction.
3. **Finish**: `paid`, or `failed` with the item back in stock.

The database itself enforces the rules, so no code path can break them:

- `CHECK (stock >= 0)`: overselling is impossible, whatever the code does.
- Unique index on `(product_id, user_id)` for orders that did not fail: one item per person.
- `UNIQUE (user_id, idem_key)`: a double click or a client retry finds the first order and gets
  the first answer back; it is never paid twice.
- The provider keeps one record per order id; on a timeout the shop voids it (a refund if the
  charge went through after all) and returns the item.
- If the process dies between the steps, `reconcile` settles the `pending` order with the provider.

### Three ways to take an item (`FS_STRATEGY`)

```sql
-- update (recommended): one statement, the row is locked only for that instant
UPDATE fs_products SET stock = stock - 1
 WHERE id = $1 AND stock > 0 AND starts_at <= now() RETURNING price_cents;

-- for_update: lock the row, read, write (the lock is held across two round trips)
SELECT stock ... FOR UPDATE;  UPDATE fs_products SET stock = $2 ...;

-- serializable: read then write with no lock, SERIALIZABLE + run_in_transaction retries
```

`FS_GATE=1` adds a per-process "sold out" flag: once a buy finds no stock, the next buys for that
product are answered without a query for 0.5 s (the database is still the judge).

## Run

```
python app_velo.py 8600                       # or: WORKERS=4 python app_velo.py 8600
uvicorn app_fastapi:app --port 8601           # the FastAPI version
python test_flashsale.py                      # correctness under concurrency, both frameworks
cd loadgen && cargo build --release --offline && cd ..
python run_bench.py                           # the spike benchmark
```

Settings: `FS_DB` (Postgres URL), `FS_POOL`, `FS_STRATEGY`, `FS_GATE`, and the mock provider's
`FS_PAY_LATENCY_MS` (30), `FS_PAY_FAIL_RATE` (0.05), `FS_PAY_TIMEOUT_RATE` (0.01), `FS_PAY_TIMEOUT_MS` (300).

## Results

Windows 10, i7-10510U laptop (4 cores), Postgres 16 on the same machine, 21 Dec 2026.
1,000 items, 20,000 buyers (10% double-click), released at the same moment by `loadgen`;
40 database connections in total for every setup; mock payments 30 ms, 5% declined.
"Sold out" is when the last item was paid for; "done" is when all 20,000 buyers had an answer.
**After every run the invariants were checked in SQL: all held, every time** (exactly 1,000 paid,
nothing oversold, nobody with two, every paid order charged once, no charge on a failed order).

**2,000 connections at once**

| setup | sold out | done | req/s | p50 | p99 | CPU | RAM |
|---|---|---|---|---|---|---|---|
| veloapi, 3.14, 1 process | 15.0 s | 43 s | 510 | 5.2 s | 9.1 s | 0.6 | 114 MB |
| veloapi, 3.14, 4 processes | 10.2 s | 29 s | 758 | 0.8 s | 7.6 s | 1.4 | 260 MB |
| veloapi, 3.14t, 1 process | 8.5 s | 29 s | 748 | 0.7 s | 7.8 s | 0.8 | 134 MB |
| FastAPI, 3.14, 1 process | 32.5 s | 100 s | 204 | 9.0 s | 22.5 s | 0.9 | 256 MB |
| FastAPI, 3.14t, 1 process | 21.8 s | 67 s | 328 | 5.2 s | 16.5 s | 0.9 | 282 MB |
| FastAPI, 3.14, 4 processes | crashed | | | | | | |
| veloapi 4 proc., `for_update` | 7.5 s | 29 s | 767 | 2.4 s | 5.5 s | 1.2 | 262 MB |
| veloapi 4 proc., `serializable` | 10.6 s | 20 s | 1,103 | 0.9 s | 10.7 s | 1.9 | 261 MB |
| veloapi 4 proc., gate | 5.4 s | 7 s | 3,124 | 0.14 s | 4.6 s | 1.8 | 260 MB |
| veloapi 3.14t, gate | **4.4 s** | **6.5 s** | **3,402** | 0.19 s | 3.6 s | 1.7 | 136 MB |

FastAPI with `--workers 4` on Windows: uvicorn's worker processes use the `select()` event loop,
which takes at most 512 sockets; at 2,000 connections a worker failed ("too many file descriptors
in select()") and requests hung. (Linux has no such limit.) veloapi took 2,000 connections in
every setup without an error.

**400 connections (so that FastAPI with 4 processes can run), three runs each**

| setup | sold out | done | req/s | p50 | p99 | CPU | RAM |
|---|---|---|---|---|---|---|---|
| veloapi, 3.14, 4 processes | 4.3-6.0 s | 12-16 s | 1,340-1,860 | 160-220 ms | 1.7-3.4 s | 1.7-2.5 | 210 MB |
| FastAPI, 3.14, 4 processes | 4.5-8.5 s | 23-32 s | 690-950 | 330-360 ms | 1.8-2.1 s | 2.2-2.8 | 310 MB |

In one FastAPI run, 99 requests got no answer within 30 s.

**Payments that hang** (2% charged but never answer, 1 s timeout; 400 connections, 4 processes):
both versions stayed correct. 91 orders timed out: 41 had been charged and were refunded, 50 were
voided before the charge arrived; all 91 items went back on sale and were sold again.

**What this shows**

- Correctness comes from the database, not from the framework: a `CHECK`, two unique indexes, a
  conditional `UPDATE` and idempotent payments. Every version, strategy and load was exactly right.
- Most buyers are told "sold out". Answering them fast is what decides how a sale feels: the
  per-process gate (no query once sold out) took veloapi from 29 s to 6.5 s to answer everyone.
- veloapi answered 2-4x faster than FastAPI under the spike, and held 2,000 connections where
  uvicorn's multi-process mode on Windows broke.
- Free-threaded 3.14t: one process did as well as four 3.14 processes, with half the memory.
- The three strategies were all correct; their speed differs less than the run-to-run noise on
  this laptop. `update` is the simplest to write and holds the row lock for the shortest time, so
  it is the one to use. `serializable` needs retries (2 buyers got "busy, try again").
- The first try, where the mock payment service shared the shop's 40 connections, collapsed: payments
  waited for connections, timed out, items went back, and the next buyers did the same. Keep
  outside calls off the pool that the stampede is using.

## ภาษาไทย

ร้านที่เปิดขายของ 1,000 ชิ้นตามเวลา แล้วมีคนหลายหมื่นกด "ซื้อ" พร้อมกัน ต้องถูกต้อง 100%:
ห้ามขายเกินสต็อก ห้ามตัดเงินใครซ้ำ คนละ 1 ชิ้น และถ้าจ่ายเงินไม่ผ่านหรือ timeout ต้องคืนของเข้าสต็อก
routes ชุดเดียวรันได้ทั้ง veloapi (driver Postgres ใน Rust) และ FastAPI + asyncpg

**ถูกต้องได้อย่างไร:** ให้ฐานข้อมูลบังคับกฎเอง โค้ดจึงทำผิดไม่ได้
- `CHECK (stock >= 0)` ขายเกินไม่ได้แน่นอน
- unique index `(product_id, user_id)` สำหรับออเดอร์ที่ไม่ล้ม: คนละ 1 ชิ้น
- `UNIQUE (user_id, idem_key)`: กดซ้ำหรือ client ส่งซ้ำ ได้ออเดอร์เดิมและคำตอบเดิม ไม่ตัดเงินซ้ำ
- ระบบจ่ายเงินเก็บได้ 1 รายการต่อออเดอร์ ถ้า timeout ร้านจะยกเลิก (ถ้าตัดเงินไปแล้วก็คืนเงิน) และคืนของ
- ถ้า process ตายกลางทาง `reconcile` จะจัดการออเดอร์ที่ค้างให้

**ผลวัด** (laptop i7 4 คอร์, ของ 1,000 ชิ้น, คนซื้อ 20,000 คนพร้อมกัน, ตรวจด้วย SQL ทุกรอบ: **ถูกต้องทุกครั้ง**)

| แบบ (2,000 connection) | ขายหมดใน | ตอบครบทุกคนใน |
|---|---|---|
| veloapi 3.14t + ตัวกันหน้า DB | **4.4 วิ** | **6.5 วิ** |
| veloapi 3.14t | 8.5 วิ | 29 วิ |
| veloapi 3.14, 4 process | 10.2 วิ | 29 วิ |
| FastAPI 3.14t | 21.8 วิ | 67 วิ |
| FastAPI 3.14, 1 process | 32.5 วิ | 100 วิ |
| FastAPI 3.14, 4 process | ล่ม (uvicorn หลาย process บน Windows รับได้ไม่เกิน 512 socket) | |

ที่ 400 connection (FastAPI 4 process รับไหว) วัดอย่างละ 3 รอบ: veloapi ตอบครบใน 12-16 วิ
ส่วน FastAPI 23-32 วิ และมีรอบหนึ่งที่ FastAPI ไม่ตอบ 99 คำขอภายใน 30 วิ

**สรุป**
- ความถูกต้องมาจากฐานข้อมูล ไม่ใช่ framework ทุกแบบถูกต้องหมด
- คนส่วนใหญ่จะได้คำตอบว่า "ของหมด" การตอบกลุ่มนี้ให้เร็วคือสิ่งที่ทำให้การขายรู้สึกลื่น
  ตัวกันหน้า DB (หมดแล้วไม่ต้อง query) ลดเวลาตอบทุกคนของ veloapi จาก 29 วิ เหลือ 6.5 วิ
- veloapi ตอบเร็วกว่า FastAPI 2-4 เท่า และรับ 2,000 connection ได้ทุกแบบ
- 3.14t process เดียวทำได้เท่า 3.14 สี่ process โดยใช้ RAM ครึ่งเดียว
- ใช้ `UPDATE ... WHERE stock > 0` (แบบ `update`): เขียนง่ายที่สุด ถูกต้อง และล็อกแถวสั้นที่สุด
- อย่าให้การเรียก service ภายนอก (เช่นระบบจ่ายเงิน) ใช้ connection pool เดียวกับคนที่แห่เข้ามาซื้อ:
  รอบแรกที่ใช้ร่วมกันทำให้จ่ายเงิน timeout ต่อกันเป็นลูกโซ่
