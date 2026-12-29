"""As `fastapi.sse`: a route with `response_class=EventSourceResponse` that yields its events."""
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, Field, model_validator

from . import EventSourceResponse

__all__ = ["EventSourceResponse", "ServerSentEvent", "format_sse_event"]


def _one_line(v: str | None) -> str | None:
    if v is not None and ("\r" in v or "\n" in v):
        raise ValueError("must be a single line")
    return v


def _event_id(v: str | None) -> str | None:
    if v is not None and "\0" in v:
        raise ValueError("must not contain null characters")
    return _one_line(v)


class ServerSentEvent(BaseModel):
    """One event. `data` is sent as JSON (also a str: with quotes), `raw_data` as it is; `retry` is in ms."""

    data: Any = None
    raw_data: str | None = None
    event: Annotated[str | None, AfterValidator(_one_line)] = None
    id: Annotated[str | None, AfterValidator(_event_id)] = None
    retry: Annotated[int | None, Field(ge=0)] = None
    comment: str | None = None

    @model_validator(mode="after")
    def _one_kind_of_data(self) -> "ServerSentEvent":
        if self.data is not None and self.raw_data is not None:
            raise ValueError("set data (sent as JSON) or raw_data (sent as it is), not both")
        return self


def format_sse_event(*, data_str: str | None = None, event: str | None = None, id: str | None = None,
                     retry: int | None = None, comment: str | None = None) -> bytes:
    """The event as it goes over the wire."""
    def lines(text: str) -> list[str]:
        return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")

    out = [f": {x}" for x in lines(comment)] if comment is not None else []
    if event is not None:
        out.append(f"event: {event}")
    if data_str is not None:
        out += [f"data: {x}" for x in lines(data_str)]
    if id is not None:
        out.append(f"id: {id}")
    if retry is not None:
        out.append(f"retry: {retry}")
    return ("\n".join(out) + "\n\n").encode()
