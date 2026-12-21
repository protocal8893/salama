"""The gateway's HTTP API, one definition for veloapi and FastAPI (fw is either module).

POST /v1/chat/completions   OpenAI-compatible; "stream": true answers with server-sent events
POST /chat                  {"message": "..."} -> the answer as plain text, streamed
GET  /v1/usage              the caller's own usage (its key)
GET  /admin/stats           X-Admin-Token; every key, the cache, the mode
GET  /health

Clients send "Authorization: Bearer <key>" (keys and their limits: GW_KEYS, see gateway.py).
"""
from __future__ import annotations

import json
import os

from pydantic import BaseModel, ConfigDict, Field

import gateway as gw


class Message(BaseModel):
    role: str = Field(..., max_length=32)
    content: str = Field(..., max_length=200_000)


class ChatCompletionIn(BaseModel):
    model_config = ConfigDict(extra="allow")  # other OpenAI fields pass through to the upstream
    model: str = Field("mock", max_length=200)
    messages: list[Message] = Field(..., min_length=1, max_length=500)
    stream: bool = False
    max_tokens: int | None = Field(None, ge=1, le=100_000)
    temperature: float | None = Field(None, ge=0, le=2)


class ChatIn(BaseModel):
    message: str = Field(..., min_length=1, max_length=200_000)
    max_tokens: int | None = Field(None, ge=1, le=100_000)


def bearer(authorization: str | None) -> str | None:
    if authorization and authorization[:7].lower() == "bearer ":
        return authorization[7:].strip()
    return None


def make_router(fw, rust_relay: bool = False):
    """rust_relay: stream answers with veloapi.ProxyStream (veloapi only)."""
    APIRouter, Header, HTTPException = fw.APIRouter, fw.Header, fw.HTTPException
    JSONResponse = getattr(fw, "JSONResponse", None) or fw.responses.JSONResponse
    StreamingResponse = getattr(fw, "StreamingResponse", None) or fw.responses.StreamingResponse
    api = APIRouter()
    SSE = {"cache-control": "no-cache", "x-accel-buffering": "no"}

    def error(e: gw.GatewayError):
        return JSONResponse(e.body(), status_code=e.status, headers=e.headers())

    @api.post("/v1/chat/completions", tags=["llm"])
    async def chat_completions(body: ChatCompletionIn, authorization: str | None = Header(None)):
        try:
            slot = gw.LIMITER.acquire(bearer(authorization))
        except gw.GatewayError as e:
            return error(e)
        payload = body.model_dump(exclude_none=True)
        prompt_tokens = sum(gw.estimate_tokens(m.content) for m in body.messages)
        if not body.stream:
            try:
                r, _, _ = await gw.open_upstream(payload)
            except gw.GatewayError as e:
                slot.release(prompt_tokens, 0, "upstream_failed")
                return error(e)
            try:
                data = json.loads(await r.aread())
            finally:
                await r.aclose()
            usage = data.get("usage") or {}
            slot.release(prompt_tokens, usage.get("completion_tokens", 0), "completed")
            return JSONResponse(data, status_code=r.status_code)
        cache_key = gw.CACHE.key(payload) if gw.CACHE_ON else None
        if cache_key is not None:
            hit = gw.CACHE.get(cache_key)
            if hit is not None:
                return StreamingResponse(gw.replay(hit, body.model, slot, prompt_tokens),
                                         media_type="text/event-stream", headers={**SSE, "x-cache": "hit"})
        if rust_relay:
            return gw.proxy_stream(fw, payload, slot, prompt_tokens, cache_key)
        try:
            r, upstream, _ = await gw.open_upstream(payload)
        except gw.GatewayError as e:
            slot.release(prompt_tokens, 0, "upstream_failed")
            return error(e)
        if r.status_code != 200:  # 4xx from the upstream: pass it on
            data = await r.aread()
            await r.aclose()
            slot.release(prompt_tokens, 0, f"upstream_{r.status_code}")
            return JSONResponse(json.loads(data or b"{}"), status_code=r.status_code)
        return StreamingResponse(gw.relay(r, slot, prompt_tokens, body.model, cache_key, upstream),
                                 media_type="text/event-stream", headers=SSE)

    @api.post("/chat", tags=["llm"])
    async def chat(body: ChatIn, authorization: str | None = Header(None)):
        try:
            slot = gw.LIMITER.acquire(bearer(authorization))
        except gw.GatewayError as e:
            return error(e)
        payload = {"model": "mock", "stream": True, "messages": [{"role": "user", "content": body.message}]}
        if body.max_tokens:
            payload["max_tokens"] = body.max_tokens
        prompt_tokens = gw.estimate_tokens(body.message)
        try:
            r, upstream, _ = await gw.open_upstream(payload)
        except gw.GatewayError as e:
            slot.release(prompt_tokens, 0, "upstream_failed")
            return error(e)
        return StreamingResponse(gw.relay(r, slot, prompt_tokens, "mock", None, upstream, plain_text=True),
                                 media_type="text/plain; charset=utf-8", headers=SSE)

    @api.get("/v1/usage", tags=["llm"])
    def usage(authorization: str | None = Header(None)) -> dict:
        key = bearer(authorization)
        stats = gw.LIMITER.stats()
        if key not in stats:
            raise HTTPException(401, "invalid API key")
        return {"key": key, **stats[key]}

    @api.get("/admin/stats", tags=["admin"])
    def admin_stats(x_admin_token: str | None = Header(None)) -> dict:
        if x_admin_token != gw.ADMIN_TOKEN:
            raise HTTPException(403, "admin token required")
        return {"pid": os.getpid(), "mode": "rust" if rust_relay else "python", "keys": gw.LIMITER.stats(),
                "cache": {"on": gw.CACHE_ON, "entries": len(gw.CACHE.items), "hits": gw.CACHE.hits, "misses": gw.CACHE.misses}}

    @api.get("/health", tags=["meta"])
    def health() -> dict:
        return {"ok": True, "pid": os.getpid(), "mode": "rust" if rust_relay else "python"}

    return api
