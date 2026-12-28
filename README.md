# salama

[ภาษาไทย](https://github.com/protocal8893/salama/blob/main/README.th.md)

Python web APIs written the FastAPI way, with a Rust core. You keep the decorators, type hints and Pydantic
models; HTTP, routing, validation and JSON encoding run in Rust (hyper and tokio).

```bash
pip install salama pydantic
salama new myapi
cd myapi
salama run main:app --reload
```

Then open <http://127.0.0.1:8000/docs>. It needs Python 3.12, 3.13, 3.14 or 3.14t (free-threaded). Wheels are
prebuilt for Windows (x64), Linux and macOS (both x86-64 and ARM), so you do not need Rust.

> **Status: alpha.** The API may still change between versions, and salama has not been proven in production.
> Try it on a side project first, and please [report what breaks](https://github.com/protocal8893/salama/issues).

## Example

```python
from typing import Annotated

from pydantic import BaseModel, Field
from salama import Depends, HTTPException, Query, Salama

app = Salama(title="Shop")
items = {1: {"name": "Tea", "price": 3.5}}


class Item(BaseModel):
    name: str = Field(min_length=1)
    price: float = Field(gt=0)


def get_items() -> dict:
    return items


@app.get("/items/{item_id}")
def read_item(item_id: int, db: Annotated[dict, Depends(get_items)]) -> Item:
    if item_id not in db:
        raise HTTPException(404, "Item not found")
    return db[item_id]


@app.get("/search", cache=30)  # repeats within 30 seconds are answered from Rust
def search(q: str, limit: Annotated[int, Query(ge=1, le=100)] = 10) -> list:
    return [i for i in items.values() if q.lower() in i["name"].lower()][:limit]


@app.post("/items", status_code=201)
def create_item(item: Item) -> dict:
    items[len(items) + 1] = item.model_dump()
    return {"id": len(items)}
```

Save it as `main.py` and run `salama run main:app --reload`. Invalid input gets a `422` in FastAPI's format,
before your function runs.

## Moving from FastAPI

For most apps, changing the imports is enough:

```python
from fastapi import FastAPI, Depends     # before
from salama import Salama, Depends       # after
```

The backend of [full-stack-fastapi-template](https://github.com/fastapi/full-stack-fastapi-template) was tried this
way: with only its imports changed, its own 58 tests pass on salama. SQLAlchemy (sync and async), SQLModel, PyJWT,
Jinja2 and Sentry were tried too.

Some things do differ, such as stricter numbers in JSON and what middleware can see. Read the
[migration guide](https://github.com/protocal8893/salama/blob/main/docs/migrate-from-fastapi.md) before you move an app.

## What is included

- **From FastAPI:** `APIRouter`, `Depends` (also with `yield`), `response_model`, `BackgroundTasks`, `fastapi.security`,
  forms and uploads, WebSockets, streaming, middleware (also ASGI), `TestClient`, OpenAPI and `/docs`
- **Response cache:** `cache=30` on a route answers repeats without running Python
- **CORS, gzip and static files** in Rust
- **Postgres driver** in Rust that can turn rows straight into JSON (optional; asyncpg and SQLAlchemy work too)
- **Images** resized for the screen and sent as AVIF or WebP
- **WebSocket topics:** `publish(topic, ...)` reaches every subscriber, across worker processes

Not available yet: HTTP/2 and TLS (put nginx or Caddy in front), and mounting an ASGI or WSGI app of another framework.

## Speed

Requests per second, higher is better:

| Test | FastAPI + uvicorn | salama | |
|---|---:|---:|---:|
| Postgres, one row | 6,755 | 16,451 | 2.4× |
| Postgres, 20 rows | 5,190 | 12,695 | 2.4× |
| JSON body with a Pydantic model | 18,506 | 93,293 | 5.0× |
| Path and query parameters | 19,593 | 240,892 | 12.3× |
| JSON | 23,856 | 251,014 | 10.5× |

Python 3.14 with the GIL on Linux, 2 CPU cores and 2 worker processes for each server, 64 connections, 8 to 10
seconds per test, asyncpg for Postgres.

How to read this:

- **The database rows are closest to a real app.** The more time your own code and queries take, the smaller the
  difference. With a slow query every framework is equally slow.
- **These are our own measurements of the first prototype** (19 December 2026), before most of today's features. They
  have not been repeated on the current version, so measure your own app.
- **Python middleware costs a lot.** In the same tests on 3.14t, one Python middleware took JSON from 188,442 to
  48,226 requests per second (FastAPI: 21,771 to 8,399).

The scripts and raw results are in [`bench/`](https://github.com/protocal8893/salama/tree/main/bench). More tables
are in the [Thai README](https://github.com/protocal8893/salama/blob/main/README.th.md).

## Guides

- [Quickstart](https://github.com/protocal8893/salama/blob/main/docs/quickstart.md)
- [Moving from FastAPI](https://github.com/protocal8893/salama/blob/main/docs/migrate-from-fastapi.md)
- [Postgres](https://github.com/protocal8893/salama/blob/main/docs/database.md)
- [Logins and API keys](https://github.com/protocal8893/salama/blob/main/docs/security.md)
- [Forms and file uploads](https://github.com/protocal8893/salama/blob/main/docs/forms.md)
- [WebSockets](https://github.com/protocal8893/salama/blob/main/docs/websocket.md)
- [Streaming](https://github.com/protocal8893/salama/blob/main/docs/streaming.md)
- [Images](https://github.com/protocal8893/salama/blob/main/docs/images.md)

Every guide is also in Thai. Larger apps are in [`examples/`](https://github.com/protocal8893/salama/tree/main/examples).

## Working on salama itself

You need [Rust](https://rustup.rs) and Python 3.12 or newer.

```bash
git clone https://github.com/protocal8893/salama
cd salama
python -m venv .venv
# Windows:      .venv\Scripts\activate
# Linux/macOS:  source .venv/bin/activate
pip install maturin pydantic httpx asyncpg
maturin develop --release
python tests/test_app.py            # everything; the database test is skipped without Postgres
python tests/test_app.py basic ws   # only some parts
```

## License

[MIT](https://github.com/protocal8893/salama/blob/main/LICENSE)
