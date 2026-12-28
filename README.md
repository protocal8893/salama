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

| Test | FastAPI + uvicorn | salama 0.0.15 | Faster | Slowest 1%: FastAPI | Slowest 1%: salama |
|---|---:|---:|---:|---:|---:|
| Postgres, one row | 10,242 | 15,509 | 1.5× | 9.2 ms | 7.7 ms |
| Postgres, 20 rows | 8,230 | 10,652 | 1.3× | 12.5 ms | 13.5 ms |
| JSON body with a Pydantic model | 21,995 | 149,767 | 6.8× | 5.6 ms | 0.8 ms |
| Path and query parameters | 23,501 | 227,155 | 9.7× | 5.3 ms | 0.4 ms |
| JSON | 31,489 | 265,204 | 8.4× | 3.9 ms | 0.3 ms |
| JSON, with one Python middleware | 11,955 | 48,534 | 4.1× | 6.2 ms | 2.7 ms |

Python 3.14 with the GIL, 2 CPUs and 2 worker processes for each server, 64 connections, asyncpg for Postgres, median of
3 x 6 seconds, on a Linux machine of GitHub (28 December 2026). "Slowest 1%" is the time that 99% of the requests stay under.

How to read this:

- **The Postgres rows are closest to a real app.** The more time your own code and queries take, the smaller the
  difference. With a slow query every framework is equally slow.
- **The lead depends on the machine.** On a slower one, salama 0.0.14 was 1.8× as fast with one row and 1.5× with 20.
- **The other rows show what the framework itself costs,** with handlers that do almost nothing.
- **Python middleware costs a lot:** here about 80% of the requests per second in salama, and 60% in FastAPI.
- These are our own measurements, so measure your own app too.

The [script](https://github.com/protocal8893/salama/blob/main/.github/workflows/bench.yml) runs on GitHub, so you can repeat
it in a fork. All results, also for 3.14t and Granian, are in
[`bench/`](https://github.com/protocal8893/salama/blob/main/bench/results-github-0.0.15.md).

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
