# เริ่มต้นใช้งาน

[English](quickstart.md)

salama ให้คุณเขียน web API แบบ FastAPI ได้เหมือนเดิม คือใช้ decorator, type hints และ Pydantic model
ส่วน HTTP, routing, การตรวจข้อมูล และการแปลงเป็น JSON ทำใน Rust คุณเขียนแค่ Python

## 1. ติดตั้ง

ต้องมี Python 3.14 หรือ 3.14t (รุ่นที่ไม่มี GIL) ไม่ต้องติดตั้ง Rust เพราะมีไฟล์ wheel ที่ build ไว้แล้วสำหรับ
Windows, Linux และ macOS

```bash
python -m venv .venv
# Windows:      .venv\Scripts\activate
# Linux/macOS:  source .venv/bin/activate
pip install salama pydantic
```

> salama ยังไม่ขึ้น PyPI คำสั่ง `pip install salama` จึงยังหาไม่เจอ ระหว่างนี้ให้ติดตั้งจากไฟล์ wheel:
> `pip install pydantic salama-0.0.1-cp314-cp314-win_amd64.whl` (วิธี build อยู่ท้าย [README](../README.md))

> ถ้าใช้ [uv](https://docs.astral.sh/uv/): `uv venv -p 3.14t && uv pip install salama pydantic`

## 2. สร้างแอป

ให้ salama สร้างโปรเจกต์ตั้งต้นให้:

```bash
salama new myapi
cd myapi
```

หรือเขียน `main.py` เอง:

```python
from pydantic import BaseModel
from salama import Salama

app = Salama(title="My API")


class Item(BaseModel):
    name: str
    price: float
    quantity: int = 1


@app.get("/")
def hello() -> dict:
    return {"message": "Hello!"}


@app.get("/items/{item_id}")
def get_item(item_id: int, verbose: bool = False) -> dict:
    return {"id": item_id, "verbose": verbose}


@app.post("/items")
def create_item(item: Item) -> dict:
    return {"name": item.name, "total": item.price * item.quantity}
```

## 3. รัน

```bash
salama run main:app --reload
```

- `main:app` หมายถึง "ตัวแปร `app` ในไฟล์ `main.py`"
- `--reload` เริ่ม server ใหม่ทุกครั้งที่บันทึกไฟล์ `.py` ใช้ระหว่างพัฒนา
- ถ้าเรียกคำสั่ง `salama` ไม่ได้ ให้ใช้ `python -m salama run main:app` แทน

เปิด <http://127.0.0.1:8000/items/5?verbose=true>

## 4. หน้าเอกสารแบบกดลองได้

เปิด <http://127.0.0.1:8000/docs> จะเห็นทุก route พร้อมพารามิเตอร์ และปุ่ม "Try it out" ให้ลองยิงได้ทันที
schema แบบ OpenAPI 3.1 อยู่ที่ <http://127.0.0.1:8000/openapi.json>

## 5. ตรวจข้อมูลให้อัตโนมัติ

ถ้าส่งข้อมูลผิดชนิด salama จะตอบ `422` ในรูปแบบเดียวกับ FastAPI โดยไม่เรียกฟังก์ชันของคุณเลย:

```bash
curl -X POST http://127.0.0.1:8000/items -H "content-type: application/json" -d '{"price": "x"}'
```

## 6. ใช้งานจริง (production)

```bash
salama run main:app --host 0.0.0.0 --port 8000
```

salama เลือกจำนวน `--workers` ให้เอง และพิมพ์บอกตอนเริ่มว่าเลือกแบบไหน:

| Python | ค่าเริ่มต้น | เหตุผล |
|---|---|---|
| 3.14 (มี GIL) | 1 process ต่อ 1 CPU | GIL ทำให้แต่ละ process รัน Python ได้ทีละเธรด |
| 3.14t (ไม่มี GIL) | 1 process หลายเธรด | เธรดรัน Python พร้อมกันได้ และใช้หน่วยความจำน้อยกว่า |

ตั้ง `--workers N` และ `--threads N` เองได้ถ้าต้องการ ถ้ามีหลาย process แต่ละตัวมีหน่วยความจำของตัวเอง
list หรือ dict ในโค้ดจะไม่ได้ใช้ร่วมกัน ให้เก็บข้อมูลในฐานข้อมูล (หรือใช้ `--workers 1`)

## 7. เขียนเทสต์

`pip install httpx pytest` แล้วบันทึกไฟล์นี้เป็น `test_main.py` ข้าง `main.py` และรัน `python -m pytest`:

```python
from salama.testclient import TestClient

from main import app

client = TestClient(app)


def test_item():
    assert client.get("/items/5").json() == {"id": 5, "verbose": False}
```

## เมื่อมีอะไรผิด

salama ตรวจแอปตอนเริ่ม แล้วบอกว่าต้องแก้ตรงไหน เช่น:

```
salama: error: get_user(): the path '/users/{user_id}' has {user_id} but the function has
no parameter 'user_id'; add `user_id: str` (or int) to get_user()
salama: error: port 8000 is in use (another server is running on it); try --port 8001, or stop the other server
```

ต่อไป: [ย้ายแอปจาก FastAPI](migrate-from-fastapi.th.md)
