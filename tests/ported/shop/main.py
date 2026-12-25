import json
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware

from . import errors
from .config import Settings, get_settings
from .db import SCHEMA, connect
from .routers import auth, orders, products


class RequestIdMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, header: str = "X-Request-ID"):
        super().__init__(app)
        self.header = header

    async def dispatch(self, request: Request, call_next):
        request.state.request_id = request.headers.get(self.header) or uuid.uuid4().hex
        response = await call_next(request)
        response.headers[self.header] = request.state.request_id
        return response


async def verify_version(x_api_version: str | None = Header(None)):
    if x_api_version == "0":
        raise HTTPException(status_code=426, detail="upgrade your client")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        con = connect(settings.database)
        con.executescript(SCHEMA)
        con.close()
        app.state.started = time.time()
        yield

    app = FastAPI(title=settings.app_name, version="1.2.0", description="A small shop", lifespan=lifespan,
                  dependencies=[Depends(verify_version)], contact={"name": "Shop", "url": "https://shop.test"},
                  license_info={"name": "MIT"}, servers=[{"url": "/"}], swagger_ui_parameters={"persistAuthorization": True})
    app.state.settings = settings
    app.dependency_overrides[get_settings] = lambda: settings

    app.add_middleware(CORSMiddleware, allow_origins=["https://shop.test"], allow_credentials=True, allow_methods=["*"], allow_headers=["*"],
                       expose_headers=["X-Request-ID"])
    app.add_middleware(GZipMiddleware, minimum_size=1000)
    app.add_middleware(RequestIdMiddleware, header="X-Request-ID")

    @app.middleware("http")
    async def process_time(request: Request, call_next):
        start = time.perf_counter()
        response = await call_next(request)
        response.headers["X-Process-Time"] = f"{time.perf_counter() - start:.4f}"
        return response

    errors.install(app)

    api = APIRouter(prefix="/api/v1")
    api.include_router(auth.router)
    api.include_router(products.router)
    api.include_router(orders.router)
    app.include_router(api)

    @app.get("/", include_in_schema=False)
    async def home():
        return RedirectResponse("/docs", status_code=307)

    @app.get("/health", tags=["ops"], summary="Is it alive?")
    async def health(request: Request) -> dict[str, str | bool]:
        return {"status": "ok", "started": request.app.state.started > 0, "request_id": request.state.request_id}

    @app.get("/robots.txt", response_class=PlainTextResponse)
    async def robots():
        return "User-agent: *\nDisallow: /api"

    @app.get("/hello/{name}", response_class=HTMLResponse)
    async def hello(name: str):
        return f"<h1>Hello {name}</h1>"

    @app.get("/boom")
    async def boom():
        raise RuntimeError("a bug")

    @app.post("/echo")
    async def echo(request: Request):
        raw = await request.body()
        try:
            data = await request.json()
        except json.JSONDecodeError as e:
            raise HTTPException(400, f"not JSON at {e.pos}")
        chunks = [c async for c in request.stream()]
        return {"size": len(raw), "data": data, "stream": sum(map(len, chunks)), "a": request.query_params.getlist("a"),
                "query": str(request.query_params), "type": request.headers["Content-Type"], "has": "X-Nope" in request.headers}

    @app.get("/raw")
    async def raw():
        return Response(content=b"\x00\xff", media_type="application/x-thing", headers={"X-Two": "1"})

    @app.get("/accepted")
    async def accepted():
        return Response(status_code=202)

    @app.get("/feedlines")
    async def feedlines():
        async def lines():
            for i in range(3):
                yield f"line {i}\n"
        return StreamingResponse(lines(), media_type="text/plain")

    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
    return app


app = create_app()
