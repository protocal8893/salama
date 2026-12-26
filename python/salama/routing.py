"""As `fastapi.routing`: `APIRouter`, and `APIRoute` as `generate_unique_id_function` and `app.routes` see it."""
from __future__ import annotations

import inspect
import re
from typing import Any, Callable

from . import APIRouter

__all__ = ["APIRoute", "APIRouter"]


def generate_unique_id(route: "APIRoute") -> str:
    """The operationId of a route that has none: name, path and method, as FastAPI makes it."""
    return re.sub(r"\W", "_", f"{route.name}{route.path_format}") + "_" + sorted(route.methods)[0].lower()


class APIRoute:
    """A route, to look at: `path`, `methods`, `name`, `tags`... Only `operation_id` can be set."""

    def __init__(self, method: str, path: str, endpoint: Callable, meta: dict, name: str):
        self.path = self.path_format = path
        self.methods = {method}
        self.endpoint = endpoint
        self.name = name
        self._meta = meta

    @property
    def tags(self) -> list:
        return self._meta.get("tags") or []

    @property
    def operation_id(self) -> str | None:
        return self._meta.get("operation_id")

    @operation_id.setter
    def operation_id(self, value: str | None) -> None:
        self._meta["operation_id"] = value

    @property
    def summary(self) -> str | None:
        return self._meta.get("summary")

    @property
    def description(self) -> str:
        return self._meta.get("doc") or self._meta.get("description") or inspect.getdoc(self.endpoint) or ""

    @property
    def include_in_schema(self) -> bool:
        return self._meta.get("include_in_schema", True)

    @property
    def deprecated(self) -> bool | None:
        return self._meta.get("deprecated")

    @property
    def status_code(self) -> int | None:
        return self._meta.get("status_code")

    def __repr__(self) -> str:
        return f"APIRoute(path={self.path!r}, name={self.name!r}, methods={sorted(self.methods)})"
