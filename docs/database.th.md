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

## ส่งแถวออกเป็น JSON ตรงๆ

`fetch_json` / `fetchrow_json` แปลงแถวเป็น JSON ใน Rust โดยไม่ต้องสร้าง object ของ Python
คืนค่าจาก handler ได้เลย เป็นทางที่เร็วที่สุดสำหรับรายการยาวๆ

```python
@app.get("/api/products")
async def products():
    return await db.fetch_json("SELECT id, name, price FROM products ORDER BY id")
```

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
