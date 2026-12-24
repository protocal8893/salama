# ฟอร์มและการอัปโหลดไฟล์

[English](forms.md)

เขียนเหมือน FastAPI และไม่ต้องติดตั้งอะไรเพิ่ม (ไม่ต้องใช้ `python-multipart`) เพราะอ่านฟอร์มใน Rust

## ช่องข้อความ

```python
from typing import Annotated
from salama import Form, Salama

app = Salama()

@app.post("/login")
def login(username: Annotated[str, Form(min_length=2)], password: Annotated[str, Form()], remember: bool = Form(False)):
    return {"hello": username}
```

ใช้ได้ทั้ง `<form method="post">` ธรรมดา (urlencoded) และ `multipart/form-data` ชนิดข้อมูล ขีดจำกัด `alias=`
ค่าเริ่มต้น enum และ `list[...]` (ชื่อเดียวส่งมาหลายค่า) ใช้เหมือน query parameter ถ้าผิดจะตอบ `422` ตามปกติ
ช่องข้อความที่เว้นว่างถือว่าไม่ได้ส่งมา

ถ้ามีหลายช่อง ใช้ model ได้:

```python
class Signup(BaseModel):
    name: str
    age: int | None = None

@app.post("/signup")
def signup(data: Annotated[Signup, Form()]):
    return data
```

## ไฟล์

```python
from salama import File, Form, UploadFile

@app.post("/avatar")
async def avatar(file: UploadFile, caption: Annotated[str, Form()] = ""):
    data = await file.read()
    return {"name": file.filename, "type": file.content_type, "size": file.size}

@app.post("/album")
def album(files: list[UploadFile]):          # ใน handler แบบ `def` ให้อ่านจาก file.file
    return [len(f.file.read()) for f in files]

@app.post("/raw")
def raw(file: Annotated[bytes, File()]):     # เอาแค่เนื้อไฟล์
    return len(file)
```

ถ้าไม่บังคับส่ง ใช้ `file: UploadFile | None = None` และหน้า `/docs` จะมีปุ่มเลือกไฟล์ให้

- **ขนาด:** request หนึ่งครั้งส่งได้ไม่เกิน 16 MB ถ้าเกินจะตอบ `413` ปรับได้ด้วย
  `Salama(max_body_bytes=100 * 1024 * 1024)` ข้อมูลทั้งหมดเก็บใน RAM ไม่ได้เขียนลงไฟล์ชั่วคราว
  จึงควรตั้งเท่าที่เครื่องรับไหวเมื่อมีคนอัปโหลดพร้อมกันหลายคน และต้องส่งให้เสร็จใน 60 วินาที (ปรับที่ `body_timeout=`)
- **ชื่อไฟล์** มาจากผู้ส่ง อย่าใช้ `file.filename` เป็น path โดยตรง ให้ตั้งชื่อใหม่เอง
- **ชนิดไฟล์** ก็มาจากผู้ส่งเช่นกัน ถ้าเป็นรูป ใช้ `images.transform()` ([รูปภาพ](images.th.md)) ซึ่งจะแจ้ง error ถ้าไม่ใช่รูปจริง
- ถ้าผู้ใช้ไม่ได้เลือกไฟล์ ถือว่าไม่ได้ส่งมา จะตอบ `422` หรือใช้ค่าเริ่มต้นถ้ามี
- ฟอร์มที่ส่งมาไม่ครบหรือรูปแบบเสียจะตอบ `400`
- ฟอร์มกับ JSON body อยู่ใน request เดียวกันไม่ได้ salama จะแจ้งตั้งแต่ตอนเริ่มแอป

## ไม่ประกาศชื่อช่องไว้ก่อน

```python
@app.post("/any")
def any_form(request: Request):
    form = request.form()             # เขียน `await request.form()` ก็ได้
    return {"names": list(form), "tags": form.getlist("tag")}
```

## การทดสอบ

```python
from salama.testclient import TestClient   # ต้องมี httpx

client = TestClient(app)
client.post("/login", data={"username": "ann", "password": "x"})
client.post("/avatar", files={"file": ("me.png", b"...", "image/png")}, data={"caption": "hi"})
```
