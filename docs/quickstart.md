# Quickstart

[ภาษาไทย](quickstart.th.md)

salama lets you write web APIs the FastAPI way (decorators, type hints, Pydantic models), while
HTTP, routing, validation and JSON encoding run in Rust. You only write Python.

## 1. Install

You need Python 3.14 (or 3.14t, the free-threaded build). No Rust toolchain is needed: wheels are
prebuilt for Windows, Linux and macOS.

```bash
python -m venv .venv
# Windows:      .venv\Scripts\activate
# Linux/macOS:  source .venv/bin/activate
pip install salama pydantic
```

> salama is not on PyPI yet, so `pip install salama` finds nothing. Until then install the wheel file:
> `pip install pydantic salama-0.0.1-cp314-cp314-win_amd64.whl` (how to build it: end of the [README](../README.md)).

> With [uv](https://docs.astral.sh/uv/): `uv venv -p 3.14t && uv pip install salama pydantic`

## 2. Create an app

Let salama write a starter project:

```bash
salama new myapi
cd myapi
```

or write `main.py` yourself:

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

## 3. Run it

```bash
salama run main:app --reload
```

- `main:app` means "the variable `app` in `main.py`".
- `--reload` restarts the server when you save a `.py` file. Use it while developing.
- `python -m salama run main:app` works too, if the `salama` command is not on your PATH.

Open <http://127.0.0.1:8000/items/5?verbose=true>.

## 4. Interactive docs

Open <http://127.0.0.1:8000/docs>: every route with its parameters, and a "Try it out" button.
The raw OpenAPI 3.1 schema is at <http://127.0.0.1:8000/openapi.json>.

## 5. Validation for free

Send a wrong type and salama answers `422` with the same error format as FastAPI, before your
function runs:

```bash
curl -X POST http://127.0.0.1:8000/items -H "content-type: application/json" -d '{"price": "x"}'
```

## 6. Run in production

```bash
salama run main:app --host 0.0.0.0 --port 8000
```

`--workers` is chosen for you and the choice is printed at startup:

| Python | Default | Why |
|---|---|---|
| 3.14 (with the GIL) | one process per CPU | the GIL lets only one thread run Python per process |
| 3.14t (free-threaded) | one process, many threads | threads run Python in parallel; less memory |

Set `--workers N` and `--threads N` yourself to override. With several processes each one has its own
memory: a list or dict in your code is not shared between them, so keep data in a database (or use
`--workers 1`).

## 7. Test it

`pip install httpx pytest`, save this as `test_main.py` next to `main.py` and run `python -m pytest`:

```python
from salama.testclient import TestClient

from main import app

client = TestClient(app)


def test_item():
    assert client.get("/items/5").json() == {"id": 5, "verbose": False}
```

## When something is wrong

salama checks your app at startup and tells you what to fix, for example:

```
salama: error: get_user(): the path '/users/{user_id}' has {user_id} but the function has
no parameter 'user_id'; add `user_id: str` (or int) to get_user()
salama: error: port 8000 is in use (another server is running on it); try --port 8001, or stop the other server
```

Next: [moving an app from FastAPI](migrate-from-fastapi.md).
