"""App exercising Request, Response, CORS and middleware. Used by test_app.py.

python tests/app_features.py PORT [WORKERS]
"""
import os
import sys

from salama import JSONResponse, PlainTextResponse, Request, Response, Salama

app = Salama()
app.add_cors(allow_origins=["https://good.example"], allow_credentials=True)


@app.middleware("http")
async def add_timing_header(request: Request, call_next):
    if request.headers.get("x-block") == "1":
        return JSONResponse({"detail": "blocked by middleware"}, status_code=403)
    response = await call_next(request)
    response.headers["x-middleware"] = "yes"
    return response


@app.get("/req/{item_id}")
async def echo_request(item_id: int, request: Request) -> dict:
    return {
        "method": request.method,
        "path": request.path,
        "item_id": item_id,
        "path_params": request.path_params,
        "query": request.query_params,
        "agent": request.headers.get("user-agent"),
    }


@app.post("/raw")
async def raw(request: Request) -> dict:
    return {"len": len(request.body), "json": request.json()}


@app.post("/created")
async def created() -> Response:
    return JSONResponse({"ok": True}, status_code=201, headers={"location": "/things/1"})


@app.get("/text")
async def text() -> Response:
    return PlainTextResponse("hello")


@app.get("/pid")
async def pid() -> dict:
    return {"pid": os.getpid()}


if __name__ == "__main__":
    workers = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    app.run("127.0.0.1", int(sys.argv[1]), threads=2, workers=workers)
