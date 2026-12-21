"""LLM gateway logic shared by the veloapi and FastAPI apps.

Clients call the gateway with their own API key; the gateway checks the key, applies that
key's limits, forwards the request to an upstream LLM API (trying the next one when one fails
before answering), streams the answer back token by token, counts tokens and logs usage.

Config (environment):
  LLM_UPSTREAMS   comma-separated base URLs, tried in order (default: two local mock LLMs)
  LLM_API_KEY     key sent upstream as "Authorization: Bearer ..." (a real provider needs it)
                  A real provider: LLM_UPSTREAMS=https://api.example.com LLM_API_KEY=... and
                  GW_MODE=python (the Rust relay speaks plain http:// only). Not tested here:
                  the tests and benchmarks use the free mock LLM (bench/src/bin/mockllm.rs).
  GW_KEYS         client keys: "key:requests_per_minute:max_streams,..." (default k1 unlimited-ish, demo small)
  GW_MODE         veloapi only: "rust" relays the upstream stream in Rust (no Python per token),
                  "python" (default) relays with httpx in Python, like the FastAPI app
  GW_CACHE        1: identical requests are answered from memory (streamed, no upstream call)
  GW_USAGE_LOG    file to append one JSON line per request to (default: none)
  GW_FIRST_BYTE   seconds an upstream gets to start answering before the next is tried (30)
  GW_IDLE         seconds without a token before a stream is cut (60)
"""
from __future__ import annotations

import asyncio
import collections
import hashlib
import json
import os
import threading
import time

import httpx

UPSTREAMS = [u.strip().rstrip("/") for u in os.environ.get("LLM_UPSTREAMS", "http://127.0.0.1:9100,http://127.0.0.1:9101").split(",") if u.strip()]
UPSTREAM_KEY = os.environ.get("LLM_API_KEY", "")
MODE = os.environ.get("GW_MODE", "python")
CACHE_ON = os.environ.get("GW_CACHE", "0") == "1"
USAGE_LOG = os.environ.get("GW_USAGE_LOG", "")
FIRST_BYTE = float(os.environ.get("GW_FIRST_BYTE", "30"))
IDLE = float(os.environ.get("GW_IDLE", "60"))
ADMIN_TOKEN = os.environ.get("GW_ADMIN_TOKEN", "dev-admin")


def upstream_headers() -> dict:
    h = {"content-type": "application/json", "accept": "text/event-stream"}
    if UPSTREAM_KEY:
        h["authorization"] = f"Bearer {UPSTREAM_KEY}"
    return h


def estimate_tokens(text: str) -> int:
    """A rough count (about 4 bytes a token), for prompts; answers are counted exactly (one
    streamed delta = one token, as the upstream sends them)."""
    return max(1, round(len(text.encode()) / 4))


class GatewayError(Exception):
    def __init__(self, status: int, message: str, kind: str, retry_after: float | None = None):
        super().__init__(message)
        self.status, self.message, self.kind, self.retry_after = status, message, kind, retry_after

    def body(self) -> dict:
        return {"error": {"message": self.message, "type": self.kind}}

    def headers(self) -> dict:
        return {"retry-after": str(max(1, round(self.retry_after)))} if self.retry_after else {}


# ------------------------------------------------------------------ keys and limits

class KeyState:
    def __init__(self, key: str, per_minute: float, max_streams: int):
        self.key, self.per_minute, self.max_streams = key, per_minute, max_streams
        self.tokens = per_minute  # token bucket for requests
        self.stamp = time.monotonic()
        self.active = 0
        self.requests = self.prompt_tokens = self.completion_tokens = 0
        self.rejected = 0
        self.outcomes: collections.Counter = collections.Counter()


class Limiter:
    """Per-key request rate (token bucket) and streams at once. Thread-safe: on 3.14t requests
    run on many threads, and the Rust relay reports the end of a stream from its own thread."""

    def __init__(self, spec: str):
        self.lock = threading.Lock()
        self.keys: dict[str, KeyState] = {}
        for part in spec.split(","):
            if part.strip():
                key, rate, streams = part.strip().split(":")
                self.keys[key] = KeyState(key, float(rate), int(streams))

    def acquire(self, key: str | None) -> "Slot":
        st = self.keys.get(key or "")
        if st is None:
            raise GatewayError(401, "invalid API key", "invalid_api_key")
        with self.lock:
            now = time.monotonic()
            st.tokens = min(st.per_minute, st.tokens + (now - st.stamp) * st.per_minute / 60)
            st.stamp = now
            if st.tokens < 1:
                st.rejected += 1
                raise GatewayError(429, "rate limit: too many requests for this key", "rate_limit",
                                   retry_after=(1 - st.tokens) * 60 / st.per_minute)
            if st.active >= st.max_streams:
                st.rejected += 1
                raise GatewayError(429, f"this key already has {st.max_streams} streams open", "concurrency_limit", 1)
            st.tokens -= 1
            st.active += 1
            st.requests += 1
        return Slot(self, st)

    def stats(self) -> dict:
        with self.lock:
            return {k: {"active": s.active, "requests": s.requests, "rejected": s.rejected,
                        "prompt_tokens": s.prompt_tokens, "completion_tokens": s.completion_tokens,
                        "outcomes": dict(s.outcomes)} for k, s in self.keys.items()}


class Slot:
    """One admitted request: give it back exactly once (also if the stream never started)."""

    def __init__(self, limiter: Limiter, st: KeyState):
        self.limiter, self.st, self.done = limiter, st, False

    def release(self, prompt_tokens: int = 0, completion_tokens: int = 0, outcome: str = "completed", **extra) -> None:
        with self.limiter.lock:
            if self.done:
                return
            self.done = True
            self.st.active -= 1
            self.st.prompt_tokens += prompt_tokens
            self.st.completion_tokens += completion_tokens
            self.st.outcomes[outcome] += 1
        usage_log({"key": self.st.key, "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                   "outcome": outcome, **extra})

    def __del__(self):
        if not self.done:
            self.release(outcome="dropped")


_log_lock = threading.Lock()


def usage_log(entry: dict) -> None:
    if USAGE_LOG:
        line = json.dumps({"t": round(time.time(), 3), **entry}, separators=(",", ":")) + "\n"
        with _log_lock, open(USAGE_LOG, "a", encoding="utf-8") as f:
            f.write(line)


LIMITER = Limiter(os.environ.get("GW_KEYS", "k1:100000000:100000,demo:60:5"))


# ------------------------------------------------------------------ answer cache

class AnswerCache:
    """Identical requests (same model, messages, settings) get the stored answer, streamed."""

    def __init__(self, max_entries: int = 10_000):
        self.lock = threading.Lock()
        self.items: collections.OrderedDict[str, list[str]] = collections.OrderedDict()
        self.max = max_entries
        self.hits = self.misses = 0

    @staticmethod
    def key(payload: dict) -> str:
        p = {k: v for k, v in payload.items() if k not in ("stream", "user")}
        return hashlib.sha256(json.dumps(p, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def get(self, key: str) -> list[str] | None:
        with self.lock:
            v = self.items.get(key)
            if v is None:
                self.misses += 1
                return None
            self.items.move_to_end(key)
            self.hits += 1
            return v

    def put(self, key: str, tokens: list[str]) -> None:
        with self.lock:
            self.items[key] = tokens
            self.items.move_to_end(key)
            while len(self.items) > self.max:
                self.items.popitem(last=False)


CACHE = AnswerCache()


def sse_chunk(model: str, content: str | None, finish: str | None = None) -> str:
    delta = {} if content is None else {"content": content}
    ev = {"id": "chatcmpl-gw", "object": "chat.completion.chunk", "model": model,
          "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    return "data: " + json.dumps(ev, separators=(",", ":"), ensure_ascii=False) + "\n\n"


async def replay(tokens: list[str], model: str, slot: Slot, prompt_tokens: int, batch: int = 16):
    """A cached answer as an OpenAI-style stream (a few tokens per write: no waiting)."""
    outcome = "client_gone"
    try:
        for i in range(0, len(tokens), batch):
            yield "".join(sse_chunk(model, t) for t in tokens[i:i + batch])
        yield sse_chunk(model, None, "stop") + "data: [DONE]\n\n"
        outcome = "completed"
    finally:
        slot.release(prompt_tokens, len(tokens), outcome, cached=True)


def parse_tokens(sse: bytes) -> list[str] | None:
    """The answer's token texts from a captured OpenAI-style stream (None if incomplete)."""
    out = []
    done = False
    for line in sse.decode("utf-8", "replace").split("\n"):
        if not line.startswith("data: "):
            continue
        data = line[6:]
        if data == "[DONE]":
            done = True
            break
        try:
            c = json.loads(data)["choices"][0]["delta"].get("content")
        except (ValueError, KeyError, IndexError, TypeError):
            return None
        if c is not None:
            out.append(c)
    return out if done else None


# ------------------------------------------------------------------ the Python relay (httpx)

_CLIENTS: dict = {}


def client() -> httpx.AsyncClient:
    """One httpx client per event loop (veloapi runs several loops; a client belongs to one)."""
    loop = asyncio.get_running_loop()
    c = _CLIENTS.get(loop)
    if c is None:
        c = _CLIENTS[loop] = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=5, read=IDLE, write=10, pool=30),
            limits=httpx.Limits(max_connections=None, max_keepalive_connections=2000),
        )
    return c


async def close_clients() -> None:
    loop = asyncio.get_running_loop()
    c = _CLIENTS.pop(loop, None)
    if c is not None:
        await c.aclose()


async def open_upstream(payload: dict, path: str = "/v1/chat/completions") -> tuple[httpx.Response, int, list[str]]:
    """The first upstream that answers (status < 500) within FIRST_BYTE seconds."""
    attempts = []
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    for i, base in enumerate(UPSTREAMS):
        c = client()
        req = c.build_request("POST", base + path, content=body, headers=upstream_headers())
        try:
            async with asyncio.timeout(FIRST_BYTE):
                r = await c.send(req, stream=True)
        except (httpx.HTTPError, TimeoutError, OSError) as e:
            attempts.append(f"{base}: {type(e).__name__}")
            continue
        if r.status_code >= 500:
            attempts.append(f"{base}: {r.status_code}")
            await r.aclose()
            continue
        return r, i, attempts
    raise GatewayError(502, "upstream unavailable: " + "; ".join(attempts), "upstream_error")


async def relay(r: httpx.Response, slot: Slot, prompt_tokens: int, model: str, cache_key: str | None,
                upstream: int, plain_text: bool = False):
    """Relays the upstream's stream as it comes; counts tokens; caches a complete answer.
    plain_text: send only the answer text (the simple /chat endpoint: parses every event)."""
    if plain_text:
        async for x in _relay_text(r, slot, prompt_tokens, upstream):
            yield x
        return
    t0 = time.monotonic()
    tokens = 0
    outcome = "client_gone"
    kept = bytearray() if cache_key is not None else None
    tail_t = tail_d = b""
    try:
        try:
            # the bytes go through unchanged, a network read at a time (not an event at a time);
            # tokens are counted with a byte search, without parsing the JSON
            async for chunk in r.aiter_bytes():
                t = tail_t + chunk
                tokens += t.count(TOKEN_MARK)
                tail_t = t[-(len(TOKEN_MARK) - 1):]
                d = tail_d + chunk
                if DONE_MARK in d:
                    outcome = "completed"  # the client may hang up as soon as it has this
                tail_d = d[-(len(DONE_MARK) - 1):]
                if kept is not None:
                    kept += chunk
                yield chunk
            if outcome != "completed":
                outcome = "completed" if r.is_stream_consumed else "upstream_error"
        except httpx.ReadTimeout:
            outcome = "upstream_stalled"
        except httpx.HTTPError:
            outcome = "upstream_error"
        if outcome.startswith("upstream_"):
            # the answer was cut short: tell the client in the stream (it gets no [DONE])
            yield ERROR_EVENT
    finally:
        await r.aclose()  # the client left: closing the upstream connection stops the generation
        if outcome == "completed" and kept is not None:
            toks = parse_tokens(bytes(kept))
            if toks is not None:
                CACHE.put(cache_key, toks)
        slot.release(prompt_tokens, tokens, outcome, upstream=upstream, ms=round((time.monotonic() - t0) * 1e3))


TOKEN_MARK = b'"content"'
DONE_MARK = b"data: [DONE]"


async def _relay_text(r: httpx.Response, slot: Slot, prompt_tokens: int, upstream: int):
    t0 = time.monotonic()
    tokens = 0
    outcome = "client_gone"
    try:
        try:
            async for line in r.aiter_lines():
                if line == "data: [DONE]":
                    outcome = "completed"
                elif line.startswith("data: "):
                    try:
                        c = json.loads(line[6:])["choices"][0]["delta"].get("content")
                    except (ValueError, KeyError, IndexError, TypeError):
                        c = None
                    if c:
                        tokens += 1
                        yield c
            if outcome != "completed":
                outcome = "completed" if r.is_stream_consumed else "upstream_error"
        except httpx.ReadTimeout:
            outcome = "upstream_stalled"
        except httpx.HTTPError:
            outcome = "upstream_error"
        if outcome.startswith("upstream_"):
            yield "\n[error: the answer was cut short]\n"
    finally:
        await r.aclose()
        slot.release(prompt_tokens, tokens, outcome, upstream=upstream, ms=round((time.monotonic() - t0) * 1e3))


# ------------------------------------------------------------------ the Rust relay (veloapi only)

ERROR_EVENT = 'data: {"error":{"message":"the upstream stopped answering","type":"upstream_error"}}\n\n'


def proxy_stream(veloapi, payload: dict, slot: Slot, prompt_tokens: int, cache_key: str | None):
    """veloapi.ProxyStream: Rust relays the bytes; Python runs once, at the end (on_done)."""

    def on_done(stats: dict, captured: bytes | None) -> None:
        outcome = stats["outcome"]
        if outcome == "completed" and cache_key is not None and captured is not None:
            tokens = parse_tokens(captured)
            if tokens is not None:
                CACHE.put(cache_key, tokens)
        slot.release(prompt_tokens, stats["matches"], outcome, upstream=stats["upstream"], ms=round(stats["total_ms"]))

    urls = [b + "/v1/chat/completions" for b in UPSTREAMS]
    return veloapi.ProxyStream(
        urls[0], fallback=urls[1:], json=payload, headers=upstream_headers(),
        first_byte_timeout=FIRST_BYTE, idle_timeout=IDLE, count=TOKEN_MARK, done_marker=DONE_MARK,
        capture=4 * 1024 * 1024 if cache_key is not None else 0,
        response_headers={"cache-control": "no-cache", "x-accel-buffering": "no"}, error_tail=ERROR_EVENT,
        on_done=on_done,
    )
