"""url_for and TestClient.websocket_connect, written the FastAPI way. SALAMA_LINKS_FASTAPI=1: the same
checks against FastAPI. python app_links_ws.py prints [name, result] pairs as JSON."""
import json
import os
import tempfile

if os.environ.get("SALAMA_LINKS_FASTAPI"):
    from fastapi import APIRouter, Depends, FastAPI as App, HTTPException, Request, WebSocket, WebSocketDisconnect, WebSocketException
    from fastapi.staticfiles import StaticFiles
    from fastapi.testclient import TestClient
else:
    from salama import APIRouter, Depends, HTTPException, Request, Salama as App, WebSocket, WebSocketDisconnect, WebSocketException
    from salama.staticfiles import StaticFiles
    from salama.testclient import TestClient

app = App()
router = APIRouter(prefix="/shop")
LOG = []


@app.get("/items/{item_id}")
def item(item_id: int):
    return item_id


@app.get("/files/{path:path}", name="file")
def file(path: str):
    return path


@router.get("/cart/{who}")
def cart(who: str):
    return who


@app.get("/links")
def links(request: Request):
    out = {}
    for key, name, params in [("item", "item", {"item_id": 5}), ("named, rest of the path", "file", {"path": "a/b.txt"}),
                              ("router", "cart", {"who": "ann"}), ("websocket", "echo", {"room": "r1"}),
                              ("static", "static", {"path": "/css/app.css"}), ("missing", "item", {}), ("unknown", "itm", {}),
                              ("extra", "item", {"item_id": 1, "x": 2})]:
        try:
            out[key] = str(request.url_for(name, **params))
        except Exception as e:  # noqa: BLE001
            out[key] = type(e).__name__
    return out


@app.websocket("/echo/{room}")
async def echo(ws: WebSocket, room: str, q: str = ""):
    await ws.accept(subprotocol="chat" if "chat" in ws.headers.get("sec-websocket-protocol", "") else None)
    await ws.send_json({"room": room, "q": q, "cookie": ws.cookies.get("a"), "h": ws.headers.get("x-h"),
                        "link": str(ws.url_for("item", item_id=1)), "me": str(ws.url_for("echo", room="z"))})
    try:
        while True:
            m = await ws.receive()
            if m["type"] == "websocket.disconnect":
                LOG.append(m["code"])
                return
            if m.get("text") == "bye":
                await ws.close(4001, "you said bye")
                return
            if m.get("text") is not None:
                await ws.send_text(m["text"].upper())
            else:
                await ws.send_bytes(m["bytes"][::-1])
    finally:
        LOG.append("cleaned up")


async def token(ws: WebSocket, token: str = ""):
    if token == "http":
        raise HTTPException(401, "no")
    if token != "ok":
        raise WebSocketException(1008, "bad token")
    return token


@app.websocket("/private")
async def private(ws: WebSocket, t: str = Depends(token)):
    await ws.accept()
    raise WebSocketException(4400, "later")


@app.websocket("/refuse")
async def refuse(ws: WebSocket):
    await ws.close(4003, "not you")


app.include_router(router)
app.mount("/static", StaticFiles(directory=tempfile.mkdtemp()), name="static")


def closed(fn):
    try:
        fn()
    except WebSocketDisconnect as e:
        return [getattr(e, "status_code", None) or e.code, "" if hasattr(e, "status_code") else e.reason]
    return "open"


def results():
    out = []
    c = TestClient(app)
    out.append(("links", c.get("/links").json()))
    out.append(("links behind a host", c.get("/links", headers={"Host": "shop.test:81"}).json()["item"]))
    out.append(("app.url_path_for", [app.url_path_for("item", item_id=7), app.url_path_for("echo", room="b")]))
    c.cookies.set("a", "1")
    with c.websocket_connect("/echo/r?q=2", headers={"X-H": "h"}) as ws:
        out.append(("first message", ws.receive_json()))
        ws.send_text("héllo ไทย")
        out.append(("text", ws.receive_text()))
        ws.send_bytes(b"\x00\x01\xff")
        out.append(("bytes", list(ws.receive_bytes())))
        big = "x" * 70_000
        ws.send_text(big)
        out.append(("70 kB", ws.receive_text() == big.upper()))
        ws.send_text("m" * 200)
        out.append(("receive()", ws.receive() == {"type": "websocket.send", "text": "M" * 200}))
        ws.send_text("")
        out.append(("empty", ws.receive_text()))
        out.append(("no subprotocol", ws.accepted_subprotocol))
        with c.websocket_connect("/echo/two") as other:
            out.append(("two at once", other.receive_json()["room"]))
    out.append(("handler finished when the block ends", LOG[-2:]))
    with c.websocket_connect("/echo/r", subprotocols=["x", "chat"]) as ws:
        ws.receive_json()
        ws.send_text("bye")
        out.append(("closed by the handler", closed(ws.receive_text)))
        out.append(("subprotocol", ws.accepted_subprotocol))
    with c.websocket_connect("/echo/r") as ws:
        ws.receive_json()
        ws.close(4000)
    out.append(("closed by the test", LOG[-2:]))

    def connect(path):
        def go():
            with c.websocket_connect(path) as ws:
                ws.receive_text()
        return go
    out.append(("refused in a dependency", closed(connect("/private"))))
    out.append(("HTTPException in a dependency", closed(connect("/private?token=http"))))
    out.append(("WebSocketException after accept", closed(connect("/private?token=ok"))))
    out.append(("refused by the handler", closed(connect("/refuse"))))
    return out


if __name__ == "__main__":
    print(json.dumps(results(), ensure_ascii=False))
