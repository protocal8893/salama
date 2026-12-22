# ใช้ Postgres กับ veloapi

[English](database.md)

`veloapi.Postgres` คือ driver Postgres ที่เขียนด้วย Rust (tokio-postgres) pool เดียวใช้ร่วมกันทุกเธรด
และทุก event loop ใน process หน้าตาเหมือน asyncpg ย้ายโค้ดมาได้เลยไม่ต้องแก้

```python
from veloapi import Postgres

db = Postgres("postgresql://user:pass@127.0.0.1:5432/shop", max_size=20)

rows = await db.fetch("SELECT id, name FROM products WHERE price < $1", 1000)   # list ของ dict
row  = await db.fetchrow("SELECT * FROM products WHERE id = $1", 7)             # dict หรือ None
n    = await db.fetchval("SELECT count(*) FROM orders")                         # ค่าเดียว
done = await db.execute("UPDATE products SET stock = 0 WHERE id = $1", 7)       # จำนวนแถวที่เปลี่ยน
```

เปิดใน lifespan ของแอป และปิดตอน shutdown (`db.close()`)

## เข้ารหัสการเชื่อมต่อ (TLS)

ตั้งใน DSN ด้วยชื่อเดียวกับที่ libpq และ psql ใช้:

```python
db = Postgres("postgresql://user:pass@db.example.com/shop?sslmode=verify-full&sslrootcert=/etc/ssl/db-ca.pem")
```

| `sslmode` | เข้ารหัส | ตรวจว่า server เป็นตัวจริง |
|---|---|---|
| `disable` | ไม่ | ไม่ |
| `prefer` (ค่าเริ่มต้น) | ถ้า server รองรับ | ไม่ |
| `require` | เสมอ ไม่งั้นไม่ต่อ | ไม่ (ถ้าใส่ `sslrootcert` จะเหมือน `verify-ca`) |
| `verify-ca` | เสมอ | ใบรับรองต้องมาจาก CA ที่เชื่อถือ |
| `verify-full` | เสมอ | และต้องเป็นของชื่อ host ใน DSN ด้วย |

**ถ้าฐานข้อมูลอยู่คนละเครื่อง ให้ใช้ `verify-full`** เพราะ `prefer` และ `require` กันได้แค่คนที่แอบฟัง
กันคนที่ปลอมตัวเป็น server ไม่ได้

- `sslrootcert`: ไฟล์ PEM ของ CA (ผู้ให้บริการคลาวด์มีให้ดาวน์โหลด) หรือใบรับรอง self-signed ของ server เอง
  ถ้าไม่ใส่ หรือใส่ `sslrootcert=system` จะใช้ CA ของระบบปฏิบัติการ (ต่างจาก libpq ที่ไปหา
  `~/.postgresql/root.crt`)
- ชื่อ host ต้องอยู่ใน *subject alternative names* ของใบรับรอง ไม่ใช้ช่อง CN แบบเก่า
  ถ้าใน DSN เป็นเลข IP ใบรับรองต้องระบุ IP นั้นด้วย
- ตั้งค่าผิดหรืออ่านไฟล์ไม่ได้ จะโยน `ValueError` ตั้งแต่ตอนสร้าง pool ส่วนใบรับรองที่ไม่ผ่านการตรวจ
  จะทำให้ query โยน `DatabaseUnavailable` (503) โดยดูสาเหตุได้ใน log ของ server
- `channel_binding=require` ผูกการส่งรหัสผ่านเข้ากับการเชื่อมต่อนั้นด้วย (เฉพาะ SCRAM)
- ต่างจาก libpq ตรงที่ `prefer` จะไม่ลองใหม่แบบไม่เข้ารหัสถ้า TLS handshake ล้มเหลว
  ถ้า TLS ของ server เสีย ให้ใช้ `disable`
- ยังไม่รองรับ client certificate (`sslcert`, `sslkey`) และรายการเพิกถอน (`sslcrl`)

ดูว่าตอนนี้เข้ารหัสอยู่ไหม: `SELECT ssl, version FROM pg_stat_ssl WHERE pid = pg_backend_pid()`

TLS ใช้ rustls: รองรับ TLS 1.2 และ 1.3 ไม่ต้องติดตั้ง OpenSSL

## ส่งแถวออกเป็น JSON ตรงๆ

`fetch_json` / `fetchrow_json` แปลงแถวเป็น JSON ใน Rust โดยไม่ต้องสร้าง object ของ Python
คืนค่าจาก handler ได้เลย เป็นทางที่เร็วที่สุดสำหรับรายการยาวๆ

```python
@app.get("/api/products")
async def products():
    return await db.fetch_json("SELECT id, name, price FROM products ORDER BY id")
```

## ดึงข้อมูลที่เกี่ยวข้องโดยไม่เกิด N+1

ความผิดพลาดที่พบบ่อย: ดึงรายการมา 1 query แล้ว query เพิ่มอีกครั้งต่อทุกแถว โพสต์ 50 อันจึงเป็น 51 query

```python
posts = await db.fetch("SELECT id, author_id, title FROM posts ORDER BY id DESC LIMIT 50")
for p in posts:
    p["comments"] = await db.fetch("SELECT ... FROM comments WHERE post_id = $1", p["id"])   # N+1
```

ใช้ `asyncio.gather` ก็แค่ซ่อนปัญหา query ยังถูกส่งครบทุกตัว และแย่ง connection จากคนอื่น

**แถวลูกของรายการ**: `fetch_children` ดึงทั้งหมดด้วย query เดียว แล้วแจกให้แต่ละแถว

```python
await db.fetch_children(posts, "comments",
    "SELECT post_id, id, text FROM comments WHERE post_id = ANY($1) ORDER BY id", key="post_id")
# ทุกโพสต์มี post["comments"] แล้ว ถ้าไม่มีคอมเมนต์จะได้ []
```

**ค้นด้วย key**: loader รวบรวม `load` ที่เรียกในเวลาใกล้กัน แล้วส่งเป็น query เดียว

```python
users = db.loader("SELECT id, name FROM users WHERE id = ANY($1)")     # สร้างครั้งเดียว ไว้ข้างๆ db

async def with_author(p):
    return {**p, "author": await users.load(p["author_id"])}           # dict หรือ None

return await asyncio.gather(*map(with_author, posts))                   # ผู้เขียนทุกคนใน query เดียว
```

- `load` ต้องทำงานพร้อมกัน (`asyncio.gather` หรือ `users.load_many(ids)`) ถ้าเขียน
  `for ... await users.load(...)` ธรรมดา แต่ละตัวจะรอตัวก่อนหน้า กลายเป็น N query เหมือนเดิม
- request ที่เข้ามาพร้อมกันบน event loop เดียวกันก็ใช้ query ร่วมกัน และ key ซ้ำส่งครั้งเดียว
- ไม่ใช่ cache: ถามฐานข้อมูลใหม่ทุกครั้ง ข้อมูลจึงไม่เก่า และผู้เรียกแต่ละคนได้ dict ของตัวเอง
- `many=True` ได้ list ของแถวต่อ key, `key="post_id"` บอกชื่อคอลัมน์ key ถ้าไม่ใช่ `id`
  และค่าอื่นๆ ส่งเป็น `$2`, `$3`... ได้: `db.loader(sql, user_id, key="episode_id")`
- key เป็น `int` หรือ `str` ถ้าคอลัมน์เป็น uuid ให้เขียน
  `SELECT id::text AS id ... WHERE id = ANY($1::text[]::uuid[])`
- ใน transaction ให้ใช้ `tx.loader(...)` และ `tx.fetch_children(...)`

ถ้าต้องการ "3 อันล่าสุดของแต่ละแถว" ต้องใช้ `LATERAL` ดูตัวอย่างใน
`examples/anime/loadtest/nplus1_app.py` ซึ่งดึงหน้าเดียวกัน 5 วิธี

ผลวัดจากหน้านั้น (อนิเมะ 24 เรื่อง พร้อมสตูดิโอ รีวิว และคนรีวิว, 32 connections, ไม่ใช้ response cache
วัดวิธีละรอบเดียว 8 วินาที บนโน้ตบุ๊กที่รัน Postgres และตัวยิงด้วย จึงเป็นตัวเลขคร่าวๆ):

| | query ต่อ request | req/s | p50 |
|---|---|---|---|
| วนลูป (N+1) | 121 | 65 | 415 ms |
| `asyncio.gather` (N+1) | 121 | 72 | 439 ms |
| `db.loader` | 2.2 (4 ถ้ามา request เดียว) | 265 | 102 ms |
| `fetch_children` | 4 | 729 | 38 ms |
| SQL ก้อนเดียวด้วย `jsonb_agg` | 1 | 353 | 70 ms |

ถ้าเป็นรายการกับแถวลูก ให้ใช้ `fetch_children` ก่อน เพราะ loader ต้องสร้าง task และ future ของ Python
ต่อการค้นหนึ่งครั้ง และแถวสุดท้ายแสดงว่า query น้อยกว่าไม่ได้แปลว่าเร็วกว่าเสมอไป

## Transaction

```python
async with db.transaction() as tx:          # จบ block = COMMIT, ถ้า error = ROLLBACK
    await tx.execute("UPDATE accounts SET balance = balance - $1 WHERE id = $2", 100, a)
    await tx.execute("UPDATE accounts SET balance = balance + $1 WHERE id = $2", 100, b)
```

- ใน block ให้ใช้ `tx` ไม่ใช่ `db` (`db` จะไปหยิบ connection อื่น ซึ่งอยู่นอก transaction)
- เลือกระดับได้: `db.transaction(isolation="repeatable read")` หรือ `"serializable"`
  ถ้าไม่ระบุใช้ค่าของ server (read committed)
- ถ้างานถูกยกเลิกกลางทาง (client ปิดไป, หมดเวลา) transaction จะถูก rollback และ connection
  ที่ไม่แน่ใจสถานะจะไม่ถูกคืนเข้า pool

### ชนกันแล้วทำใหม่ให้อัตโนมัติ

ภายใต้ `serializable` (และบางครั้ง `repeatable read`) ถ้า transaction สองตัวชนกัน Postgres จะยกเลิก
ตัวหนึ่ง (SQLSTATE 40001) หรือสองตัวอาจรอกันเอง (deadlock, 40P01) วิธีที่ถูกคือทำทั้ง transaction
ใหม่ ซึ่ง `run_in_transaction` ทำให้:

```python
async def transfer(tx, a, b, amount):
    bal = await tx.fetchval("SELECT balance FROM accounts WHERE id = $1", a)
    if bal < amount:
        raise HTTPException(409, "เงินไม่พอ")
    await tx.execute("UPDATE accounts SET balance = $1 WHERE id = $2", bal - amount, a)
    await tx.execute("UPDATE accounts SET balance = balance + $1 WHERE id = $2", amount, b)

await db.run_in_transaction(transfer, a, b, 100, isolation="serializable")
```

มันเรียก `transfer(tx, ...)` และถ้าเจอ 40001/40P01 จะ rollback รอสุ่มไม่กี่มิลลิวินาที แล้วเรียกใหม่
(สูงสุด `retries=10` ครั้ง) ฟังก์ชันจึงต้องแก้ฐานข้อมูลผ่าน `tx` เท่านั้น error อื่นจะโยนออกมาทันที

## เขียนหลายแถวทีเดียว

```python
await db.executemany("INSERT INTO views (product_id, at) VALUES ($1, $2)", rows)
```

ส่งทุกแถวไปที่ server ในรอบเดียว และสำเร็จทั้งหมดหรือไม่สำเร็จเลย (ถ้าอยู่ใน `transaction()`
จะเป็นส่วนหนึ่งของ transaction นั้น)

## Error

error จาก Postgres จะโยน `veloapi.PgError` (เป็น `RuntimeError`) ที่มี:

- `e.sqlstate`: รหัส 5 ตัว เช่น `"23505"` (ข้อมูลซ้ำกับ unique)
- `e.constraint`: ชื่อ constraint ที่ระบุในข้อความ เช่น `"orders_user_key"`

```python
try:
    await db.execute("INSERT INTO users (email) VALUES ($1)", email)
except PgError as e:
    if e.sqlstate == "23505":
        raise HTTPException(409, "อีเมลนี้สมัครแล้ว")
    raise
```

ถ้าติดต่อฐานข้อมูลไม่ได้ (ล่ม, กำลัง restart, ไม่มี connection ว่างทันเวลา) จะโยน
`veloapi.DatabaseUnavailable` ซึ่งตอบ **503** พร้อม `Retry-After` ถ้า handler ไม่ได้จับไว้
และ pool จะต่อใหม่เองเมื่อฐานข้อมูลกลับมา

## ชนิดข้อมูล

| Postgres | Python |
|---|---|
| bool, int2/4/8, float4/8 | bool, int, float |
| numeric | float; ได้ `decimal.Decimal` แบบแม่นยำเมื่อใช้ `Postgres(url, numeric="decimal")` |
| text, varchar, char, name | str |
| timestamptz / timestamp / date | datetime (มี timezone) / datetime / date |
| json, jsonb | dict / list |
| text[], int4[], int8[] | list |
| void (เช่น `SELECT pg_sleep(1)`) | None |

พารามิเตอร์ที่เป็น `Decimal` ส่งแบบแม่นยำเสมอ เมื่อใช้ `numeric="decimal"` แล้ว `fetch_json`
จะเขียนตัวเลขครบทุกหลัก (`0.1 + 0.2` ได้ `0.3`) ชนิดอื่นให้ cast ใน SQL (`::text`)

## ตัวอย่าง

`examples/flashsale` (ร้าน flash sale ที่ห้ามขายเกินเด็ดขาด) ใช้ UPDATE แบบมีเงื่อนไข, transaction,
`run_in_transaction` และ unique constraint ร่วมกัน และเทียบ 3 วิธีตัดสต็อกตอนมีคนแย่งซื้อพร้อมกันหลายพันคน
