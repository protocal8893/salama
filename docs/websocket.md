# WebSockets with veloapi

[ภาษาไทย](websocket.th.md)

The API is FastAPI's (Starlette's) `WebSocket`. The socket itself is handled by Rust: frames,
masking, pings, close handshakes, size limits, send queues and broadcasting. Python only runs
your handler.

```python
from veloapi import Velo, WebSocket, WebSocketDisconnect

app = Velo()

@app.websocket("/ws/echo")
async def echo(ws: WebSocket):
    await ws.accept()
    try:
        while True:
            text = await ws.receive_text()
            await ws.send_text(f"you said: {text}")
    except WebSocketDisconnect as e:
        print("left with code", e.code)
```

A handler must be `async def` and have a parameter annotated `WebSocket`. Path, query and header
parameters work as in other routes, and Rust checks them before the handler runs (a bad one gets
HTTP 422 instead of the upgrade). Dependencies (`Depends`) work too. Middleware does not run
for WebSocket routes.

## The WebSocket object

| | |
|---|---|
| `await ws.accept(subprotocol=None)` | answer the upgrade (101). Until then nothing is sent |
| `await ws.receive_text()` / `receive_bytes()` / `receive_json()` | the next message; `WebSocketDisconnect(code, reason)` when the client has left |
| `await ws.receive()` | `{"type": "websocket.receive", "text" or "bytes": ...}` or `{"type": "websocket.disconnect", "code": ...}` |
| `async for m in ws.iter_text()` (`iter_bytes`, `iter_json`) | messages until the client leaves; the loop just ends |
| `await ws.send_text(s)` / `send_bytes(b)` / `send_json(obj)` | queue a message (see "Slow clients") |
| `await ws.close(code=1000, reason="")` | close. Before `accept()`: refuse (the client gets HTTP 403) |
| `ws.subscribe(topic)` / `ws.unsubscribe(topic)` | receive what is published to `topic` |
| `ws.publish(topic, data, include_self=False)` | send to the topic's other subscribers |
| `ws.headers`, `ws.query_params`, `ws.path_params`, `ws.url_path`, `ws.id`, `ws.dropped` | |

What happens without you writing it:

- A handler that returns or fails without `accept()`: the client gets HTTP 403.
- A handler that returns after `accept()`: the connection is closed with 1000. One that raises:
  1011 (and the traceback is printed). `WebSocketDisconnect` escaping the handler is not an error.
- Pings from the client are answered; a close from the client is answered and ends the receive.
- Bad frames close the connection with the right code: unmasked or malformed 1002, invalid
  UTF-8 in a text message 1007, a message over `max_message` 1009.

## Route options

```python
@app.websocket("/ws/feed", max_message=1 << 20, queue=256, slow="drop",
               ping_interval=20, idle_timeout=60, origins=None, inbox=64)
```

| option | default | |
|---|---|---|
| `max_message` | 1 MiB | bigger messages (also split into fragments) close the connection with 1009 |
| `queue` | 256 | outgoing messages that may wait for this client |
| `slow` | `"drop"` | what to do when `queue` is full, see below |
| `ping_interval` | 20 s | Rust sends a ping this often (0 = never) |
| `idle_timeout` | 60 s | close (1001) when nothing at all (data, pong) came from the client this long (0 = never) |
| `origins` | `None` (any) | allowed `Origin` headers, e.g. `["https://example.com"]`; others get HTTP 403. Set it when browsers send cookies to this endpoint (cross-site WebSocket hijacking) |
| `inbox` | 64 | received messages waiting for the handler. When full, Rust stops reading the socket, so a client sending faster than the handler reads is slowed down by TCP instead of filling memory |

Open WebSockets are limited by `Velo(max_connections=...)` (default 10,000), counted apart from
HTTP connections; over the limit a new one gets HTTP 503. `veloapi.websocket_stats()` gives this
process's `open`, `accepted` and `dropped` counts.

## Slow clients

A client on a bad network reads slower than you send. Each connection has a queue of `queue`
messages; when it is full:

- `slow="drop"` (default): the new message is dropped and counted (`ws.dropped`). Good for live
  data, where the next update replaces the one lost. `send_*()` does not wait.
- `slow="close"`: the client is disconnected with 1008 ("too slow"); `send_*()` raises
  `WebSocketDisconnect(1008)`. Good when a client must not miss messages and can reload.
- `slow="wait"`: `send_*()` waits until there is room (backpressure). Nothing is lost, but the
  handler runs at the client's speed.

`publish()` never waits: a subscriber whose queue is full misses that message (with `"close"`
it is disconnected).

## Broadcasting: publish / subscribe

```python
import veloapi

@app.websocket("/ws/room/{room}")
async def chat(ws: WebSocket, room: str):
    await ws.accept()
    ws.subscribe(room)
    async for text in ws.iter_text():
        ws.publish(room, text)              # everyone else in the room

@app.post("/rooms/{room}/announce")
def announce(room: str, text: str) -> dict:
    return {"sent": veloapi.publish(room, text)}   # from any route, thread or task
```

`veloapi.publish(topic, data)` takes `str`, `bytes` or anything JSON. The frame is built once
and handed to every subscriber's queue in Rust, without the GIL: one Python call reaches
thousands of clients. A connection leaves its topics when it closes. `veloapi.topics()` gives
the subscriber count per topic.

With `app.run(workers=N)`, `publish()` also reaches the subscribers in the other worker
processes: the message goes through the master process, as cache invalidations do (no Redis
needed on one machine). Several machines need a broker of your own (Redis pub/sub, NATS,
Postgres LISTEN/NOTIFY) whose listener calls `veloapi.publish()`.

## Coming from FastAPI

The handler code is the same: `accept`, `receive_*`, `send_*`, `iter_*`, `close`,
`WebSocketDisconnect`. What differs:

- Broadcasting: in FastAPI you keep a set of connections and loop over them (in Python, one
  `await send` per client). Here: `subscribe` + `publish`, the loop is in Rust.
- Keepalive, idle timeout, size limit, slow-client policy and origin check are route options
  instead of server settings or code of your own.
- `ws.state`, `ws.client`, `ws.cookies` and `ws.scope` are not available.

## Example and measurements

`examples/iot` is a live dashboard: simulated devices send readings over WebSocket or HTTP, the
server keeps rolling averages and raises alerts, viewers watch in the browser. The same app runs
on FastAPI for comparison; see its README for load test results (devices, viewers, fan-out
latency, slow clients, reconnect storms).
