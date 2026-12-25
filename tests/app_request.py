"""request.url / client / state / app, written the FastAPI way. SALAMA_REQUEST_FASTAPI=1: the same app on
FastAPI and uvicorn, to compare. python app_request.py PORT [event loops]"""
import os
import sys
from contextlib import asynccontextmanager
from typing import Annotated

if os.environ.get("SALAMA_REQUEST_FASTAPI"):
    from fastapi import Depends, FastAPI as App, HTTPException, Request
else:
    from salama import Depends, HTTPException, Request, Salama as App, WebSocket

LOOPS = []


@asynccontextmanager
async def lifespan(app):
    import asyncio
    LOOPS.append(id(asyncio.get_running_loop()))
    app.state.loop = id(asyncio.get_running_loop())  # stands for a database pool
    app.state.count = 0
    yield {"yielded": id(asyncio.get_running_loop()), "greeting": "hi"}


app = App(lifespan=lifespan)
app.state.title = "shop"


@app.middleware("http")
async def timing(request: Request, call_next):
    request.state.seen = [request.url.path]
    response = await call_next(request)
    response.headers["x-seen"] = ",".join(request.state.seen)
    return response


async def user(request: Request) -> str:
    request.state.user = request.headers.get("x-user", "nobody")
    return request.state.user


@app.get("/state", dependencies=[Depends(user)])
async def state(req: Request):
    req.state.seen.append("handler")
    try:
        req.state.missing
        missing = "found"
    except AttributeError:
        missing = "AttributeError"
    return {"user": req.state.user, "greeting": req.state.greeting, "missing": missing}


@app.get("/fresh")
async def fresh(request: Request):
    old = hasattr(request.state, "mark")
    request.state.mark = 1
    return old


@app.get("/url/{rest}")
async def url(request: Request, rest: str):
    u = request.url
    return {"url": str(u), "parts": [u.scheme, u.netloc, u.hostname, u.port, u.path, u.query, u.is_secure], "base": str(request.base_url),
            "next": str(u.include_query_params(page=2)), "without": str(u.remove_query_params("a")),
            "only": str(u.replace_query_params(q="x y")), "https": str(u.replace(scheme="https", port=None)),
            "host": str(u.replace(hostname="other.test", path="/p"))}


@app.get("/client")
async def client(request: Request):
    host, port = request.client
    return {"host": request.client.host, "port": port > 0, "same": host == request.client.host, "scheme": request.url.scheme}


@app.get("/app")
async def app_(request: Request):
    request.app.state.count += 1
    return {"same": request.app is app, "title": request.app.state.title, "count": request.app.state.count}


@app.get("/loop")
async def loop(request: Request):
    import asyncio
    here = id(asyncio.get_running_loop())
    return {"here": here, "app": app.state.loop == here, "yielded": request.state.yielded == here}


def tenant(request: Request) -> str:
    if request.client is None:
        raise HTTPException(400)
    return request.url.hostname


@app.get("/dep")
async def dep(t: Annotated[str, Depends(tenant)]):
    return t + "!"


if not os.environ.get("SALAMA_REQUEST_FASTAPI"):
    @app.websocket("/ws")
    async def ws(ws: WebSocket):
        await ws.accept()
        ws.state.x = 1
        await ws.send_json([str(ws.url), ws.client.host, ws.app is app, ws.state.greeting, ws.state.x, ws.cookies])
        await ws.close()


if __name__ == "__main__":
    if os.environ.get("SALAMA_REQUEST_FASTAPI"):
        import uvicorn
        uvicorn.run(app, port=int(sys.argv[1]), log_level="warning")
    else:
        app.run("127.0.0.1", int(sys.argv[1]), loops=int(sys.argv[2]) if len(sys.argv) > 2 else 0)
