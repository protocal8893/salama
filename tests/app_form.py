"""Forms and uploads, written the FastAPI way. SALAMA_FORM_FASTAPI=1 runs the same app on FastAPI
(needs fastapi and python-multipart), to compare the answers."""
import os
from enum import Enum
from typing import Annotated

from pydantic import BaseModel, Field, field_validator

if os.environ.get("SALAMA_FORM_FASTAPI"):
    from fastapi import FastAPI as App, Depends, File, Form, Request, UploadFile
else:
    from salama import Salama as App, Depends, File, Form, Request, UploadFile

app = App()


class Color(str, Enum):
    red = "red"
    blue = "blue"


@app.post("/login")
def login(username: Annotated[str, Form(min_length=2)], password: Annotated[str, Form()], remember: Annotated[bool, Form()] = False):
    return {"username": username, "password": password, "remember": remember}


@app.post("/types")
async def types(n: int = Form(ge=1), price: float = Form(1.5), color: Color = Form(Color.red), note: str | None = Form(None),
                tags: list[str] = Form([]), nums: Annotated[list[int] | None, Form()] = None,
                code: str = Form("ab", pattern="^[a-z]+$"), item: str = Form("", alias="item-name")):
    return {"n": n, "price": price, "color": color, "note": note, "tags": tags, "nums": nums, "code": code, "item": item}


class Signup(BaseModel):
    name: str = Field(min_length=2)
    age: int | None = None
    langs: list[str] = []

    @field_validator("name")
    @classmethod
    def no_spaces(cls, v: str) -> str:
        if " " in v:
            raise ValueError("no spaces")
        return v


@app.post("/model")
def model(data: Annotated[Signup, Form()]):
    return data


class WithFile(BaseModel):
    title: str
    file: UploadFile | None = None


@app.post("/model/file")
def model_file(data: Annotated[WithFile, Form()]):
    return {"title": data.title, "len": data.file and len(data.file.file.read())}


class Strict(BaseModel):
    model_config = {"extra": "forbid"}
    a: int


@app.post("/strict")
def strict(data: Annotated[Strict, Form()]):
    return data


async def about(file: UploadFile) -> dict:
    data = await file.read()
    return {"name": file.filename, "type": file.content_type, "size": file.size, "len": len(data), "sum": sum(data) % 65521}


@app.post("/upload")
async def upload(file: UploadFile, title: Annotated[str, Form()] = "none"):
    return {**await about(file), "title": title}


@app.post("/upload/sync")
def upload_sync(file: UploadFile = File(description="any file")):
    first = file.file.read(3)
    file.file.seek(0)
    return {"first": first.decode(), "len": len(file.file.read()), "header": file.headers["content-type"]}


@app.post("/upload/bytes")
def upload_bytes(file: Annotated[bytes, File()]):
    return {"len": len(file)}


@app.post("/upload/small")
def upload_small(file: Annotated[bytes, File(max_length=4)]):
    return {"len": len(file)}


@app.post("/upload/many")
async def upload_many(files: list[UploadFile], parts: Annotated[list[bytes], File()] = []):
    return {"files": [await about(f) for f in files], "parts": [len(p) for p in parts]}


@app.post("/upload/optional")
async def upload_optional(file: UploadFile | None = None):
    return {"got": file is not None and file.filename}


def owner(user: Annotated[str, Form()]) -> str:
    return user.upper()


@app.post("/dep")
def dep(user: Annotated[str, Depends(owner)], x: Annotated[int, Form()]):
    return {"user": user, "x": x}


@app.post("/raw")
async def raw(request: Request):
    form = await request.form()
    return {"keys": sorted(form.keys()), "a": form.getlist("a"), "last": form.get("a"),
            "file": form["f"].filename if "f" in form else None}
