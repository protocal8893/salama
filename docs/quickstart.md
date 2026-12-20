# Quickstart

[ภาษาไทย](quickstart.th.md)

veloapi lets you write web APIs the FastAPI way (decorators, type hints, Pydantic models), while
HTTP, routing, validation and JSON encoding run in Rust. You only write Python.

## 1. Install

You need Python 3.14 (or 3.14t, the free-threaded build). No Rust toolchain is needed: wheels are
prebuilt for Windows, Linux and macOS.

```bash
python -m venv .venv
# Windows:      .venv\Scripts\activate
# Linux/macOS:  source .venv/bin/activate
pip install veloapi pydantic
```

> With [uv](https://docs.astral.sh/uv/): `uv venv -p 3.14t && uv pip install veloapi pydantic`

## 2. Create an app

Let veloapi write a starter project:

```bash
veloapi new myapi
cd myapi
```

or write `main.py` yourself:

```python
from pydantic import BaseModel
from veloapi import Velo

app = Velo(title="My API")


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

## 3. Run it

```bash
veloapi run main:app --reload
```

- `main:app` means "the variable `app` in `main.py`".
- `--reload` restarts the server when you save a `.py` file. Use it while developing.
- `python -m veloapi run main:app` works too, if the `veloapi` command is not on your PATH.

Open <http://127.0.0.1:8000/items/5?verbose=true>.

## 4. Interactive docs

Open <http://127.0.0.1:8000/docs>: every route with its parameters, and a "Try it out" button.
The raw OpenAPI 3.1 schema is at <http://127.0.0.1:8000/openapi.json>.

## 5. Validation for free

Send a wrong type and veloapi answers `422` with the same error format as FastAPI, before your
function runs:

```bash
curl -X POST http://127.0.0.1:8000/items -H "content-type: application/json" -d '{"price": "x"}'
```

## 6. Run in production

```bash
veloapi run main:app --host 0.0.0.0 --port 8000
```

`--workers` is chosen for you and the choice is printed at startup:

| Python | Default | Why |
|---|---|---|
| 3.14 (with the GIL) | one process per CPU | the GIL lets only one thread run Python per process |
| 3.14t (free-threaded) | one process, many threads | threads run Python in parallel; less memory |

Set `--workers N` and `--threads N` yourself to override.

## When something is wrong

veloapi checks your app at startup and tells you what to fix, for example:

```
veloapi: error: get_user(): the path '/users/{user_id}' has {user_id} but the function has
no parameter 'user_id'; add `user_id: str` (or int) to get_user()
veloapi: error: port 8000 is in use (another server is running on it); try --port 8001, or stop the other server
```

Next: [moving an app from FastAPI](migrate-from-fastapi.md).
