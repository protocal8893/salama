"""The IoT dashboard's API, one definition for salama and FastAPI (fw is either module).

WS   /ws/device        devices send readings (JSON, one or a list per message)
WS   /ws/dashboard     viewers: a "hello", then "summary" several times a second and each "alert"
POST /api/ingest       readings over HTTP (a JSON list), for devices that only POST batches
GET  /api/summary      the current summary (+ storage and connection counts)
GET  /api/devices/{d}  a device's last reading
GET  /api/alerts       the latest alerts
GET  /                 the dashboard page

Broadcasting to viewers differs between the two frameworks and is the one part not shared:
salama: ws.subscribe("dashboard") + salama.publish(...): Rust frames each message once and
  queues it for every viewer (a viewer whose queue is full misses it), across worker processes
FastAPI: a set of viewers, each with an asyncio.Queue and a task that sends from it (the usual
  pattern; one process only: several uvicorn workers would need Redis or similar to share it)
"""
import asyncio
import json
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path

import iot

PAGE = (Path(__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
VIEWER_QUEUE = int(os.environ.get("IOT_VIEWER_QUEUE", "64"))
TOPIC = "dashboard"


class SalamaHub:
    """Viewers on salama: Rust keeps the subscriber lists and does the fan-out."""

    def __init__(self, salama):
        self.v = salama

    async def join(self, ws) -> None:
        ws.subscribe(TOPIC)

    def leave(self, ws) -> None:
        pass  # a closed connection leaves its topics by itself

    def publish(self, text: str) -> None:
        self.v.publish(TOPIC, text)

    def stats(self) -> dict:
        return {"viewers": self.v.topics().get(TOPIC, 0), **self.v.websocket_stats()}


class AsyncHub:
    """Viewers on FastAPI: one bounded queue and one sender task per viewer (a slow viewer's
    queue fills up and it misses messages, as with salama's slow="drop")."""

    def __init__(self):
        self.viewers: dict = {}
        self.dropped = 0

    async def join(self, ws) -> None:
        q: asyncio.Queue = asyncio.Queue(VIEWER_QUEUE)

        async def sender():
            try:
                while True:
                    await ws.send_text(await q.get())
            except Exception:  # the viewer is gone
                pass

        self.viewers[ws] = (q, asyncio.create_task(sender()))

    def leave(self, ws) -> None:
        q_task = self.viewers.pop(ws, None)
        if q_task:
            q_task[1].cancel()

    def publish(self, text: str) -> None:
        for q, _ in list(self.viewers.values()):
            try:
                q.put_nowait(text)
            except asyncio.QueueFull:
                self.dropped += 1

    def stats(self) -> dict:
        return {"viewers": len(self.viewers), "dropped": self.dropped}


def make(fw):
    """-> (router, lifespan) for framework module fw (salama or fastapi)."""
    is_salama = fw.__name__ == "salama"
    APIRouter, HTTPException, Request, WebSocket = fw.APIRouter, fw.HTTPException, fw.Request, fw.WebSocket
    HTMLResponse = getattr(fw, "HTMLResponse", None) or fw.responses.HTMLResponse
    api = APIRouter()
    agg = iot.Aggregator()
    hub = SalamaHub(fw) if is_salama else AsyncHub()
    driver = os.environ.get("IOT_DRIVER", "rust" if is_salama else "asyncpg")
    store = iot.Store(driver) if iot.DB_URL else None
    state = {"owner": None, "lock": threading.Lock()}

    def ingest(readings: list) -> None:
        for a in agg.add(readings):
            hub.publish(json.dumps(a, separators=(",", ":")))
        if store is not None:
            store.add(readings)

    def ws_route(path: str, **salama_kw):
        return api.websocket(path, **salama_kw) if is_salama else api.websocket(path)

    @ws_route("/ws/device", queue=16, idle_timeout=120)
    async def device(ws: WebSocket):
        await ws.accept()
        async for text in ws.iter_text():
            try:
                readings = iot.parse(text)
            except iot.BadReading as e:
                agg.rejected += 1
                await ws.send_text(json.dumps({"error": str(e)}))
                continue
            ingest(readings)

    @ws_route("/ws/dashboard", queue=VIEWER_QUEUE, idle_timeout=120)
    async def dashboard(ws: WebSocket):
        await ws.accept()
        await ws.send_text(json.dumps({"type": "hello", "sites": iot.SITES, "temp_max": iot.TEMP_MAX,
                                       "window": iot.WINDOW, "alerts": agg.recent()}))
        await hub.join(ws)
        try:
            async for _ in ws.iter_text():  # viewers send nothing: this waits for the disconnect
                pass
        finally:
            hub.leave(ws)

    @api.post("/api/ingest", tags=["iot"])
    async def ingest_http(request: Request) -> dict:
        body = request.body
        raw = await body() if callable(body) else body
        try:
            readings = iot.parse(raw)
        except iot.BadReading as e:
            agg.rejected += 1
            raise HTTPException(422, str(e))
        ingest(readings)
        return {"accepted": len(readings)}

    @api.get("/api/summary", tags=["iot"])
    def summary() -> dict:
        s = agg.summary()
        s["connections"] = hub.stats()
        s["store"] = store.stats() if store else None
        return s

    @api.get("/api/devices/{d}", tags=["iot"])
    def device_info(d: str) -> dict:
        r = agg.device(d)
        if r is None:
            raise HTTPException(404, "no readings from this device (in this process)")
        return r

    @api.get("/api/alerts", tags=["iot"])
    def alerts() -> list:
        return agg.recent()

    @api.get("/", include_in_schema=False) if not is_salama else api.get("/")
    def page():
        return HTMLResponse(PAGE)

    async def ticker(stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), iot.TICK)
            except asyncio.TimeoutError:
                pass
            hub.publish(json.dumps(agg.summary(), separators=(",", ":")))

    @asynccontextmanager
    async def lifespan(_app):
        # salama enters the lifespan on every event loop: the first one runs the ticker and the store
        loop = asyncio.get_running_loop()
        with state["lock"]:
            mine = state["owner"] is None
            if mine:
                state["owner"] = loop
        if not mine:
            yield
            return
        stop = asyncio.Event()
        tasks = [asyncio.create_task(ticker(stop))]
        if store is not None:
            await store.open()
            tasks.append(asyncio.create_task(store.run(stop)))
        try:
            yield
        finally:
            stop.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            if store is not None:
                await store.close()

    return api, lifespan
