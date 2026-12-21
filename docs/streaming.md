# Streaming responses with veloapi

[ภาษาไทย](streaming.th.md)

Send a response a piece at a time: LLM tokens, server-sent events, progress, large exports.
veloapi has three tools for this:

| | what it streams | Python per chunk |
|---|---|---|
| `StreamingResponse` | what a generator yields | yes |
| `EventSourceResponse` | server-sent events from a generator | yes |
| `ProxyStream` | another server's response, relayed by Rust | no |

## StreamingResponse

```python
import asyncio
from veloapi import StreamingResponse

@app.get("/count")
async def count():
    async def numbers():
        for i in range(10):
            yield f"{i}\n"            # str or bytes
            await asyncio.sleep(1)
    return StreamingResponse(numbers())
```

It works the same as FastAPI's `StreamingResponse(content, status_code, headers, media_type)`,
and adds the following:

- **Both kinds of generator.** Async generators run on the event loop, sync generators on a
  thread of their own. A `def` handler can also return an async generator.
- **Backpressure.** At most `buffer` chunks (default 16) wait for a slow client; after that the
  generator waits. A client that stops reading never fills the server's memory.
- **The client hangs up.** An async generator is cancelled at once: `CancelledError` is raised
  where it waits, then its `finally` blocks run, so close what it opened there (an upstream
  request, a database cursor). A sync generator stops at its next `yield`.
- **`timeout=` seconds.** After this time the stream ends.
- **Errors mid-stream.** The status line has already been sent, so the error cannot become a
  500. What was sent stays sent, then the connection is cut. The client sees an incomplete
  response, not a complete one, and the error is logged.
- **Coalescing.** Chunks a generator yields without waiting in between (for example several
  tokens that came in one network read) go out as one write. Nothing is delayed: they are
  sent the moment the generator waits. This makes many small chunks cheap.
- **Never compressed or cached.** `add_gzip` and `cache=` leave streams alone.

## Server-sent events

```python
from veloapi import EventSourceResponse

@app.get("/events")
async def events():
    async def gen():
        yield "plain data"
        yield {"event": "price", "id": "42", "data": {"sku": "A1", "price": 990}}   # dict data -> JSON
        yield {"comment": "a comment line"}
    return EventSourceResponse(gen(), ping=15, retry=3000)
```

- An event is a `str` (the data) or a dict with any of `data`, `event`, `id`, `retry` and
  `comment`. Multi-line data is split into `data:` lines.
- `ping=15` sends a `: ping` comment after 15 s of silence, so proxies and browsers keep the
  connection open.
- `retry=` sets how long (ms) the browser waits before reconnecting.
- The headers are `Content-Type: text/event-stream`, `Cache-Control: no-cache` and
  `X-Accel-Buffering: no` (stops nginx from buffering).
- `format_sse(event)` gives the text of one event, if you build the stream yourself.

## ProxyStream: relay another server's stream from Rust

A gateway in front of an LLM, a video or a big file mostly passes bytes along. `ProxyStream`
does this in Rust: it opens the upstream request and forwards each piece as it arrives. Python
is not called per chunk and does not hold the GIL meanwhile.

```python
from veloapi import ProxyStream

@app.post("/v1/chat/completions")
def chat(body: ChatIn):
    def log_usage(stats, captured):          # once, at the end (on a Rust thread)
        usage.add(stats["matches"], stats["outcome"])
    return ProxyStream(
        "http://llm-a:8080/v1/chat/completions",
        fallback=["http://llm-b:8080/v1/chat/completions"],
        json=body.model_dump(),
        headers={"authorization": f"Bearer {UPSTREAM_KEY}"},
        first_byte_timeout=30, idle_timeout=60,
        count='"content"', done_marker="data: [DONE]",
        error_tail='data: {"error":{"message":"upstream stopped"}}\n\n',
        on_done=log_usage,
    )
```

- **Fallback.** The next upstream is tried when one cannot be reached, answers 5xx, or sends
  nothing within `first_byte_timeout`. Nothing has reached the client at that point, so the
  switch is safe. When every upstream fails the client gets 502.
- **The client hangs up.** The upstream connection is closed at once, so the upstream stops
  generating (and stops costing money).
- **`idle_timeout`** (no data for this long) and **`timeout`** (the whole stream) end it. An
  upstream that fails mid-stream sends `error_tail` last; without one the connection is cut.
- **`on_done(stats, captured)`** is called once with:
  - `outcome`: completed, client_gone, upstream_stalled, upstream_error, upstream_failed or timeout
  - `upstream` (index) and `attempts`
  - `status`, `bytes`, `events` (SSE events)
  - `matches`: how often `count` appeared, e.g. LLM tokens
  - `first_byte_ms` and `total_ms`

  `captured` holds the first `capture` bytes, for caching the answer.
- **Limits.** It speaks plain `http://` only (a private network, a local model server, a TLS
  sidecar). For an https API, call it from Python (httpx) and return a `StreamingResponse`.

## Measured

`examples/llmgateway` is a full LLM gateway (API keys, limits, usage, fallback, cache) on
veloapi and FastAPI, with load tests up to thousands of concurrent streams. The README there
has the numbers.
