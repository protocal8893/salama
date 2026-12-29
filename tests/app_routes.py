"""Routers that are changed after their routes were made, route_class, handlers that yield, and dependencies that
refuse a request before its input is reported wrong. SALAMA_ROUTES_FASTAPI=1 runs the same app on FastAPI, to compare."""
import asyncio
import inspect
import json
import os
from collections.abc import AsyncIterable, Iterable
from typing import Annotated

from pydantic import BaseModel, Field

if os.environ.get("SALAMA_ROUTES_FASTAPI"):
    from fastapi import APIRouter, BackgroundTasks, Depends, FastAPI as App, Header, HTTPException, Path, Query, Request, Response
    from fastapi.exceptions import RequestValidationError
    from fastapi.responses import JSONResponse, StreamingResponse
    from fastapi.routing import APIRoute, iter_route_contexts
    from fastapi.sse import EventSourceResponse, ServerSentEvent
else:
    from salama import APIRouter, BackgroundTasks, Depends, Salama as App, Header, HTTPException, Path, Query, Request, Response
    from salama.exceptions import RequestValidationError
    from salama.responses import JSONResponse, StreamingResponse
    from salama.routing import APIRoute, iter_route_contexts
    from salama.sse import EventSourceResponse, ServerSentEvent

app = App()
log: list = []


class Item(BaseModel):
    name: str = Field(min_length=2)
    price: float = 1.5


@app.get("/log")
def read_log():
    out, log[:] = list(log), []
    return out


# ---- dependencies run before a 422
def login(x_token: Annotated[str | None, Header()] = None):
    log.append("login")
    if x_token != "secret":
        raise HTTPException(401, "who are you?")
    return "ann"


async def login_async(x_token: Annotated[str | None, Header()] = None):
    return login(x_token)


def page(limit: Annotated[int, Query(le=100)] = 10):
    log.append("page")
    return limit


def session():
    log.append("open")
    try:
        yield "db"
    except HTTPException as e:
        log.append(f"failed {e.status_code}")
        raise
    finally:
        log.append("close")


@app.post("/guard/sync")
def guard_sync(item: Item, user=Depends(login)):
    return [user, item.name]


@app.post("/guard/async")
async def guard_async(item: Item, user=Depends(login_async)):
    return [user, item.name]


@app.put("/guard/route/{item_id}", dependencies=[Depends(login)])
def guard_route(item_id: int, q: list[int] = Query(default=[])):
    return [item_id, q]


@app.get("/guard/page")
def guard_page(p=Depends(page), user=Depends(login), db=Depends(session)):
    return [p, user, db]


@app.post("/guard/session")
def guard_session(item: Item, db=Depends(session), user=Depends(login)):
    return item.name


def outer(p=Depends(page), user=Depends(login)):
    log.append("outer")
    return [p, user]


@app.get("/guard/nested")
def guard_nested(n: int, o=Depends(outer)):
    return o


class Pattern(BaseModel):
    code: str = Field(pattern="^[a-z]+$")


@app.post("/guard/pattern")
def guard_pattern(body: Pattern, user=Depends(login)):
    return body.code


@app.get("/guard/pattern")
async def guard_pattern_query(code: Annotated[str, Query(pattern="^[a-z]+$")], user=Depends(login_async)):
    return code


@app.get("/guard/background")
def guard_background(n: int, tasks: BackgroundTasks, response: Response, user=Depends(login)):
    return n


# ---- the same name in a route and its dependency
def five(limit: int = 5, request: Request = None, item: Item | None = None):
    return [limit, request.method, item and item.name]


def tasks_dep(bg: BackgroundTasks, r: Response):
    bg.add_task(log.append, "from the dependency")
    r.headers["x-dep"] = "1"


@app.get("/names")
def names(limit: int = 100, a=Depends(five)):
    return [limit, a]


@app.get("/names/types")
def names_types(limit: str = "x", a=Depends(page)):
    return [limit, a]


@app.post("/names/request")
def names_request(request: Item, a=Depends(five)):
    return [request.name, a]


def path_id(item_id: Annotated[int, Path(ge=1)]):
    return item_id


@app.get("/names/path/{item_id}")
def names_path(item_id: str, a=Depends(path_id)):
    return [item_id, a]


@app.get("/names/tasks")
def names_tasks(tasks: BackgroundTasks, response: Response, a=Depends(tasks_dep)):
    tasks.add_task(log.append, "from the route")
    response.headers["x-route"] = "1"
    return "ok"


# ---- route_class
class Stamped(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()
        if self.path.endswith("/plain"):
            return original

        async def handler(request: Request) -> Response:
            log.append(f"before {request.method} {request.url.path}")
            try:
                response = await original(request)
            except RequestValidationError as e:
                return JSONResponse({"wrong": [x["loc"] for x in e.errors()]}, 418)
            except HTTPException as e:
                raise HTTPException(e.status_code, f"seen: {e.detail}") from None
            if hasattr(response, "body"):
                response.headers["x-length"] = str(len(json.loads(response.body)))
            response.headers["x-model"] = str(getattr(self.response_model, "__name__", None))
            return response
        return handler


stamped = APIRouter(prefix="/stamped", route_class=Stamped)


@stamped.get("/dict")
def stamped_dict(n: int = 1):
    return {"n": n, "b": 2}


@stamped.get("/model", response_model=Item, status_code=201)
async def stamped_model(response: Response):
    response.set_cookie("a", "b")
    return {"name": "tea", "price": 2, "secret": 1}


@stamped.post("/item")
def stamped_item(item: Item, user=Depends(login)) -> Item:
    return item


@stamped.get("/error")
def stamped_error():
    raise HTTPException(409, "taken")


@stamped.get("/plain")
def stamped_plain():
    return [1]


@stamped.get("/stream")
async def stamped_stream():
    async def chunks():
        yield "a"
        yield "b"
    return StreamingResponse(chunks(), media_type="text/plain")


outside = APIRouter(prefix="/outside")
outside.include_router(stamped, prefix="/v1")
app.include_router(outside)


# ---- a class whose methods are routes: changes `router.routes`
def views(router):
    def decorate(cls):
        own = set(vars(cls).values())
        mine = [r for r in router.routes if isinstance(r, APIRoute) and r.endpoint in own]
        for r in mine:
            router.routes.remove(r)
            first, *rest = inspect.signature(r.endpoint).parameters.values()
            r.endpoint.__signature__ = inspect.Signature([first.replace(default=Depends(cls)), *(
                p.replace(kind=p.KEYWORD_ONLY) for p in rest)])
            r.path = r.path.removeprefix(router.prefix)
        group = APIRouter()
        group.routes = mine
        prefix, router.prefix = router.prefix, ""
        router.include_router(group, prefix=prefix)
        return cls
    return decorate


shop = APIRouter(prefix="/shop", tags=["shop"])


@views(shop)
class Shop:
    def __init__(self, user=Depends(login), currency: str = "THB"):
        self.user, self.currency = user, currency

    @shop.get("")
    def everything(self, limit: int = 3):
        return [self.user, self.currency, limit]

    @shop.post("/{item_id}", status_code=201)
    async def add(self, item_id: int, item: Item) -> Item:
        return Item(name=f"{item.name}-{item_id}", price=item.price)


@shop.get("/later/on")
def later():
    return "later"


app.include_router(shop, prefix="/v2")

hidden = APIRouter()


@hidden.get("/gone")
def gone():
    return "still here"


@hidden.get("/kept")
def kept():
    return "kept"


hidden.routes = [r for r in hidden.routes if r.path != "/gone"]
hidden.add_api_route("/added", kept, methods=["POST", "PUT"], status_code=202)
app.include_router(hidden)


# ---- handlers that yield
@app.get("/yield/lines")
async def lines(n: int = 2):
    for i in range(n):
        yield {"i": i}


@app.get("/yield/items")
def items(db=Depends(session)) -> Iterable[Item]:
    log.append("first")
    yield {"name": "tea", "price": "3", "secret": 1}
    yield Item(name="milk")
    log.append("last")


@app.get("/yield/events", response_class=EventSourceResponse)
async def events(user=Depends(login)) -> AsyncIterable[ServerSentEvent]:
    yield ServerSentEvent(data={"a": 1}, event="start", id="1", retry=10)
    yield ServerSentEvent(data="text")
    yield ServerSentEvent(raw_data="two\nlines", comment="note")
    yield ServerSentEvent(data=Item(name="tea"))
    await asyncio.sleep(0)
    yield ServerSentEvent(comment="end")


@app.post("/yield/events", response_class=EventSourceResponse)
def events_sync(item: Item) -> Iterable[Item]:
    yield item
    yield Item(name="milk")


@app.get("/yield/headers", status_code=203)
async def yield_headers(response: Response, tasks: BackgroundTasks):
    response.headers["x-own"] = "1"
    tasks.add_task(log.append, "after the stream")
    yield 1
    log.append("streamed")


@app.get("/yield/raw", response_class=StreamingResponse)
async def raw():
    yield "a"
    yield b"b"


@app.get("/yield/error")
async def yield_error(n: int):
    yield n
