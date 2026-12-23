"""Test app for WebSockets (run by test_app.py)."""
import asyncio
import sys

from salama import Depends, Header, Salama, WebSocket, WebSocketDisconnect, publish, topics

app = Salama()
STATE = {"closed": [], "errors": 0}


@app.websocket("/ws/echo")
async def echo(ws: WebSocket):
    await ws.accept()
    while True:
        m = await ws.receive()
        if m["type"] == "websocket.disconnect":
            STATE["closed"].append(m["code"])
            return
        if "text" in m:
            await ws.send_text("echo:" + m["text"])
        else:
            await ws.send_bytes(b"echo:" + m["bytes"])


@app.websocket("/ws/json")
async def json_echo(ws: WebSocket, scale: int = 1):
    await ws.accept()
    async for obj in ws.iter_json():
        await ws.send_json({"got": obj, "scaled": obj.get("n", 0) * scale})


@app.websocket("/ws/room/{room}")
async def room(ws: WebSocket, room: str):
    await ws.accept()
    ws.subscribe(room)
    await ws.send_json({"joined": room, "id": ws.id})
    async for text in ws.iter_text():
        ws.publish(room, text)


@app.websocket("/ws/refuse")
async def refuse(ws: WebSocket):
    await ws.close()


@app.websocket("/ws/never")
async def never(ws: WebSocket):
    return None


@app.websocket("/ws/fail")
async def fail(ws: WebSocket):
    await ws.accept()
    await ws.receive_text()
    raise RuntimeError("boom")


@app.websocket("/ws/bye")
async def bye(ws: WebSocket):
    await ws.accept()
    await ws.send_text("bye")
    await ws.close(4000, "done")


@app.websocket("/ws/small", max_message=1000)
async def small(ws: WebSocket):
    await ws.accept()
    async for text in ws.iter_text():
        await ws.send_text(str(len(text)))
    STATE["closed"].append("small")


@app.websocket("/ws/origin", origins=["http://good.example"])
async def origin(ws: WebSocket):
    await ws.accept()
    await ws.send_text("ok")


@app.websocket("/ws/idle", ping_interval=0.2, idle_timeout=0.5)
async def idle(ws: WebSocket):
    await ws.accept()
    try:
        await ws.receive_text()
    except WebSocketDisconnect as e:
        STATE["closed"].append(("idle", e.code))


async def _firehose(ws: WebSocket, key: str, n: int, end_after: float):
    await ws.accept()
    try:
        for i in range(n):
            await ws.send_text(f"{i:08d}" + "x" * 1000)
        await asyncio.sleep(end_after)  # the client starts reading meanwhile: room for END
        await ws.send_text("END")
        STATE[key] = ("done", ws.dropped)
    except WebSocketDisconnect as e:
        STATE[key] = ("disconnected", e.code)


@app.websocket("/ws/firehose/drop", queue=64)
async def firehose_drop(ws: WebSocket, n: int = 20000):
    await _firehose(ws, "firehose_drop", n, 2.5)


@app.websocket("/ws/firehose/close", queue=64, slow="close")
async def firehose_close(ws: WebSocket, n: int = 20000):
    await _firehose(ws, "firehose_close", n, 0)


@app.websocket("/ws/firehose/wait", queue=64, slow="wait")
async def firehose_wait(ws: WebSocket, n: int = 3000):
    await _firehose(ws, "firehose_wait", n, 0)


@app.websocket("/ws/proto")
async def proto(ws: WebSocket):
    await ws.accept(subprotocol="v1.iot")
    await ws.send_text(ws.headers.get("x-tag", ""))


def token(x_token: str = Header(...)) -> str:
    return x_token.upper()


@app.websocket("/ws/dep")
async def with_dep(ws: WebSocket, tok: str = Depends(token)):
    await ws.accept()
    await ws.send_text(tok)


@app.websocket("/ws/quiet", ping_interval=0, idle_timeout=0.5)
async def quiet(ws: WebSocket):
    await ws.accept()
    await ws.receive_text()


@app.post("/publish/{topic}")
def do_publish(topic: str, text: str) -> dict:
    return {"sent": publish(topic, text)}


@app.get("/state")
def state() -> dict:
    return {**{k: v for k, v in STATE.items()}, "topics": topics()}


@app.get("/plain")
def plain() -> dict:
    return {"ok": True}


if __name__ == "__main__":
    app.run("127.0.0.1", int(sys.argv[1]), workers=int(sys.argv[2]) if len(sys.argv) > 2 else 1)
