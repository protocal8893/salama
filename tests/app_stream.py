"""Streamed responses test app. python tests/app_stream.py PORT

/up/* are "upstream" endpoints that the /proxy/* routes relay with ProxyStream (to this same server).
"""
import asyncio
import sys
import threading
import time

from pydantic import BaseModel

from salama import EventSourceResponse, ProxyStream, StreamingResponse, Salama

app = Salama()
app.add_gzip(10)
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8330
ME = f"http://127.0.0.1:{PORT}"
state = {"async_closed": 0, "sync_closed": 0, "produced": 0, "cached_runs": 0, "up_closed": 0, "done": []}
lock = threading.Lock()


def bump(k: str, n: int = 1) -> None:
    with lock:
        state[k] += n


@app.get("/state")
def get_state() -> dict:
    with lock:
        return {k: (list(v) if isinstance(v, list) else v) for k, v in state.items()}


@app.get("/s/sync")
def s_sync():
    def gen():
        for i in range(5):
            yield f"line {i}\n"
    return StreamingResponse(gen())


@app.get("/s/async")
async def s_async():
    async def gen():
        for i in range(5):
            yield f"tick {i}\n".encode()
            await asyncio.sleep(0.2)
    return StreamingResponse(gen(), headers={"x-kind": "async"})


@app.get("/s/from_def")
def s_from_def():
    """an async generator returned by a def handler runs on the app's event loop"""
    async def gen():
        for i in range(3):
            yield f"d{i}"
            await asyncio.sleep(0.01)
    return StreamingResponse(gen())


@app.get("/s/endless_async")
async def endless_async():
    async def gen():
        try:
            while True:
                yield "x" * 100 + "\n"
                await asyncio.sleep(0.05)
        finally:
            bump("async_closed")
    return StreamingResponse(gen())


@app.get("/s/endless_sync")
def endless_sync():
    def gen():
        try:
            while True:
                yield "y" * 100 + "\n"
                time.sleep(0.05)
        finally:
            bump("sync_closed")
    return StreamingResponse(gen())


@app.get("/s/firehose")
async def firehose():
    """as fast as it can: without backpressure this would fill memory while the client sleeps"""
    async def gen():
        chunk = b"z" * 65536
        while True:
            bump("produced")
            yield chunk
    return StreamingResponse(gen(), media_type="application/octet-stream", buffer=4)


@app.get("/s/timeout")
async def s_timeout():
    async def gen():
        while True:
            yield "t\n"
            await asyncio.sleep(0.05)
    return StreamingResponse(gen(), timeout=0.5)


@app.get("/s/cached", cache=60)
def s_cached():
    bump("cached_runs")
    return StreamingResponse(iter(["a", "b", "c"]))


@app.get("/s/json_text")
def s_json_text():
    return StreamingResponse(iter(['{"a":', "1}"]), media_type="application/json")


@app.get("/s/fails")
async def s_fails():
    async def gen():
        yield "first\n"
        await asyncio.sleep(0.1)
        raise ValueError("boom in the middle")
    return StreamingResponse(gen())


@app.get("/sse/basic")
async def sse_basic():
    async def events():
        yield "hello"
        yield {"event": "update", "id": "7", "data": {"n": 1, "text": "สวัสดี"}}
        yield {"data": "two\nlines"}
        yield {"comment": "just a comment"}
    return EventSourceResponse(events(), retry=3000, ping=None)


@app.get("/sse/ping")
async def sse_ping():
    async def events():
        await asyncio.sleep(0.75)
        yield "late"
    return EventSourceResponse(events(), ping=0.2)


@app.get("/sse/sync")
def sse_sync():
    return EventSourceResponse(iter(["a", {"event": "e", "data": "b"}]))


@app.get("/gc/hang")
async def gc_hang():
    """waits on a future nothing else refers to: only salama's own reference keeps the task"""
    await asyncio.get_running_loop().create_future()


@app.get("/gc/collect")
def gc_collect() -> dict:
    import gc
    return {"collected": gc.collect()}


# ---------------------------------------------------------------- upstream + proxy

@app.post("/up/sse")
async def up_sse(n: int = 5, delay: float = 0.02):
    async def gen():
        try:
            for i in range(n):
                yield f'data: {{"choices":[{{"delta":{{"content":"t{i}"}}}}]}}\n\n'
                await asyncio.sleep(delay)
            yield "data: [DONE]\n\n"
        finally:
            bump("up_closed")
    return StreamingResponse(gen(), media_type="text/event-stream", headers={"x-up": "yes"})


@app.post("/up/fail")
def up_fail():
    from salama import JSONResponse
    return JSONResponse({"error": "down"}, status_code=503)


@app.post("/up/stall")
async def up_stall():
    async def gen():
        yield 'data: {"choices":[{"delta":{"content":"one"}}]}\n\n'
        await asyncio.sleep(30)
        yield "data: never\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream")


class Q(BaseModel):
    q: str


@app.post("/up/echo")
async def up_echo(body: Q):
    async def gen():
        yield f"data: {body.q}\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream")


def record(stats, captured):
    with lock:
        state["done"].append({**stats, "captured": None if captured is None else captured.decode()})


@app.get("/proxy/ok")
def proxy_ok(n: int = 5, delay: float = 0.02):
    return ProxyStream(f"{ME}/up/sse?n={n}&delay={delay}", count='"content"', capture=1 << 20, on_done=record,
                       response_headers={"x-relayed": "rust"})


@app.get("/proxy/fallback")
async def proxy_fallback():
    # a closed port, then an upstream answering 503, then a good one
    return ProxyStream("http://127.0.0.1:9", fallback=[f"{ME}/up/fail", f"{ME}/up/sse?n=3"], first_byte_timeout=2,
                       count='"content"', on_done=record)


@app.get("/proxy/all_down")
def proxy_all_down():
    return ProxyStream("http://127.0.0.1:9", fallback=[f"{ME}/up/fail"], on_done=record)


@app.get("/proxy/stall")
def proxy_stall():
    return ProxyStream(f"{ME}/up/stall", idle_timeout=0.5, on_done=record)


@app.get("/proxy/stall_tail")
def proxy_stall_tail():
    return ProxyStream(f"{ME}/up/stall", idle_timeout=0.5, error_tail="event: error\ndata: stalled\n\n", on_done=record)


@app.get("/proxy/echo")
def proxy_echo():
    return ProxyStream(f"{ME}/up/echo", json={"q": "สวัสดี"}, on_done=record)


if __name__ == "__main__":
    app.run("127.0.0.1", PORT)
