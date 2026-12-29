"""Routes that `yield`: Server-Sent Events, lines of JSON or raw chunks, as in FastAPI."""
from __future__ import annotations

import asyncio
import inspect
import json
import typing
from collections import abc
from typing import Any, Callable

from . import EventSourceResponse, JSONResponse, StreamingResponse, _chunk_bytes, _hints
from .encoders import jsonable_encoder

_END = object()
_SSE_SCHEMA = {"type": "object", "properties": {"data": {"type": "string"}, "event": {"type": "string"},
                                                "id": {"type": "string"}, "retry": {"type": "integer", "minimum": 0}}}
_ITERABLES = (abc.AsyncIterable, abc.AsyncIterator, abc.AsyncGenerator, abc.Iterable, abc.Iterator, abc.Generator)


def yields(fn: Any) -> bool:
    return inspect.isasyncgenfunction(fn) or inspect.isgeneratorfunction(fn)


def _is_event(tp: Any) -> bool:
    return isinstance(tp, type) and any(c.__module__ == "salama.sse" and c.__name__ == "ServerSentEvent" for c in tp.__mro__)


def kind_of(response_class: type | None) -> str:
    if response_class is None or issubclass(response_class, JSONResponse):
        return "jsonl"
    return "sse" if issubclass(response_class, EventSourceResponse) else "raw"


def item_adapter(fn: Any, kind: str) -> Any:
    """A TypeAdapter for what `-> AsyncIterable[Item]` says is yielded, or None."""
    tp = _hints(fn).get("return")
    args = typing.get_args(tp)
    if kind == "raw" or typing.get_origin(tp) not in _ITERABLES or not args or args[0] is Any or _is_event(args[0]):
        return None
    try:
        from pydantic import TypeAdapter
        return TypeAdapter(args[0])
    except Exception:  # no pydantic, or a type that it does not know
        return None


def openapi_content(kind: str, schema: dict | None) -> dict:
    if kind == "raw":
        return {}
    if kind == "jsonl":
        return {"application/jsonl": {"itemSchema": schema or {}}}
    item = {**_SSE_SCHEMA, "properties": dict(_SSE_SCHEMA["properties"])}
    if schema is not None:
        item["required"] = ["data"]
        item["properties"]["data"] = {"type": "string", "contentMediaType": "application/json", "contentSchema": schema}
    return {"text/event-stream": {"itemSchema": item}}


def encoder(kind: str, adapter: Any, options: dict) -> Callable[[Any], bytes]:
    if kind == "raw":
        return _chunk_bytes

    def text(data: Any) -> str:
        if adapter is not None:
            return adapter.dump_json(adapter.validate_python(data, from_attributes=True), **options).decode()
        if hasattr(data, "model_dump_json"):
            return data.model_dump_json(**options)
        return json.dumps(jsonable_encoder(data))

    if kind == "jsonl":
        return lambda item: text(item).encode() + b"\n"

    def event(item: Any) -> bytes:
        from .sse import format_sse_event
        if not _is_event(type(item)):
            return format_sse_event(data_str=text(item))
        data = item.data
        if item.raw_data is not None:
            sent = item.raw_data
        elif data is None:
            sent = None
        else:
            sent = data.model_dump_json() if hasattr(data, "model_dump_json") else json.dumps(jsonable_encoder(data))
        return format_sse_event(data_str=sent, event=item.event, id=item.id, retry=item.retry, comment=item.comment)
    return event


async def _in_threads(gen: Any) -> Any:
    try:
        while (item := await asyncio.to_thread(next, gen, _END)) is not _END:
            yield item
    finally:
        try:
            gen.close()
        except ValueError:  # still running in its thread
            pass


def respond(gen: Any, close: Callable, kind: str, encode: Callable, response_class: type | None, status: int,
            background: Any) -> StreamingResponse:
    """The response that runs `gen`. `close(error)` ends the dependencies, once the stream has ended."""
    async def chunks() -> Any:
        error = None
        items = gen if hasattr(gen, "__aiter__") else _in_threads(gen)
        try:
            async for item in items:
                yield encode(item)
        except BaseException as e:
            error = e
            raise
        finally:
            try:
                await items.aclose()
            finally:
                await close(error)

    if kind == "sse":
        out = StreamingResponse(_pinged(chunks()), status, {"cache-control": "no-cache", "x-accel-buffering": "no"},
                                "text/event-stream", background)
        return out
    if kind == "jsonl":
        return StreamingResponse(chunks(), status, None, "application/jsonl", background)
    return response_class(chunks(), status_code=status, background=background)


PING_INTERVAL = 15.0


async def _pinged(chunks: Any) -> Any:
    """A comment after 15 quiet seconds, so that proxies keep the connection open."""
    waiting = None
    try:
        while True:
            if waiting is None:
                waiting = asyncio.ensure_future(chunks.__anext__())
            if not (await asyncio.wait({waiting}, timeout=PING_INTERVAL))[0]:
                yield b": ping\n\n"
                continue
            try:
                chunk = waiting.result()
            except StopAsyncIteration:
                return
            waiting = None
            yield chunk
    finally:
        if waiting is not None and not waiting.done():
            waiting.cancel()
            await asyncio.wait({waiting})
        await chunks.aclose()
