"""Response cache test app (cache= / vary= / app.cache). python tests/app_cache.py PORT"""
import itertools
import os
import sys

from salama import APIRouter, Header, HTTPException, Response, Salama

app = Salama(cache_entry_max_bytes=50_000)
app.add_gzip(500)
counter = itertools.count(1)


@app.get("/c/count", cache=60)
def count(q: str = "") -> dict:
    return {"n": next(counter), "q": q}


@app.get("/c/async", cache=60)
async def count_async() -> dict:
    return {"n": next(counter)}


@app.get("/c/short", cache=0.5)
def short() -> dict:
    return {"n": next(counter)}


@app.get("/c/vary", cache=60, vary=["X-Lang"])
def vary(x_lang: str = Header("en")) -> dict:
    return {"n": next(counter), "lang": x_lang}


@app.get("/c/auth", cache=60)
def auth(authorization: str | None = Header(None)) -> dict:
    return {"n": next(counter), "user": authorization}


@app.get("/c/err", cache=60)
def err() -> dict:
    raise HTTPException(404, f"missing {next(counter)}")


@app.get("/c/cookie", cache=60)
def cookie():
    return Response({"n": next(counter)}, headers={"set-cookie": "a=1"})


@app.get("/c/nostore", cache=60)
def nostore():
    return Response({"n": next(counter)}, headers={"cache-control": "no-store"})


@app.get("/c/big", cache=60)
def big() -> dict:
    return {"n": next(counter), "pad": "x" * 2000}


@app.get("/c/huge", cache=60)
def huge() -> dict:
    return {"n": next(counter), "pad": "y" * 100_000}  # over cache_entry_max_bytes: never stored


items = APIRouter(prefix="/c/items")


@items.get("/{item_id}", cache=60)
def item(item_id: int) -> dict:
    return {"n": next(counter), "id": item_id}


app.include_router(items)


@app.post("/c/invalidate")
def invalidate(path: str | None = None, prefix: str | None = None) -> dict:
    return {"removed": app.cache.clear() if not (path or prefix) else app.cache.invalidate(path=path, prefix=prefix)}


@app.get("/c/who", cache=60)
def who() -> dict:
    return {"pid": os.getpid(), "n": next(counter)}


@app.get("/c/stats")
def stats() -> dict:
    return app.cache.stats()


if __name__ == "__main__":
    app.run("127.0.0.1", int(sys.argv[1]), workers=int(sys.argv[2]) if len(sys.argv) > 2 else 1)
