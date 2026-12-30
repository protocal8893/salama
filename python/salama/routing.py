"""As `fastapi.routing`: `APIRouter`, and the routes in `router.routes` and `app.routes`."""
from __future__ import annotations

import contextvars
import inspect
import re
from typing import Any, Callable, Iterable, Iterator

from . import _MISSING, APIRouter, Depends, ProxyStream, Response, SalamaError, StreamingResponse, _hints, _holds_response, _response_of

__all__ = ["APIRoute", "APIRouter", "APIWebSocketRoute", "Route", "WebSocketRoute", "iter_route_contexts"]


def generate_unique_id(route: "APIRoute") -> str:
    """The operationId of a route that has none: name, path and method, as FastAPI makes it."""
    return re.sub(r"\W", "_", f"{route.name}{route.path_format}") + "_" + sorted(route.methods)[0].lower()


class Dependant:
    """What a function depends on: `call`, and `dependencies`, a Dependant for each Depends."""

    def __init__(self, call: Callable, extra: Iterable[Depends] = ()):
        self.call = call
        self.dependencies = [Dependant(d.dependency) for d in extra]
        try:
            parameters, hints = inspect.signature(call).parameters, _hints(call)
        except (TypeError, ValueError, NameError):
            return
        for name, p in parameters.items():
            tp = hints.get(name)
            meta = getattr(tp, "__metadata__", ())
            dep = next((d for d in (p.default, *meta) if isinstance(d, Depends)), None)
            if dep is not None:
                fn = dep.dependency or (tp.__origin__ if meta else tp)
                if fn is not None:
                    self.dependencies.append(Dependant(fn))

    def __repr__(self) -> str:
        return f"Dependant({getattr(self.call, '__name__', self.call)!r}, {len(self.dependencies)} dependencies)"


class Route:
    """A route for HTTP: `path`, `methods`, `endpoint`, `name`."""


class WebSocketRoute:
    """A route for WebSockets: `path`, `endpoint`, `name`."""


def _option(name: str, default: Any = None) -> property:
    def get(self) -> Any:
        v = self._meta.get(name)
        return default() if v is None and callable(default) else default if v is None else v

    def set_(self, value: Any) -> None:
        self._meta[name] = value
    return property(get, set_)


class APIRoute(Route):
    """An entry of `router.routes`: change it, move it or remove it before the router is included.

    A subclass with its own `get_route_handler()` can be given as `APIRouter(route_class=...)`: it returns an
    `async def (request) -> Response` that is called instead of the route; `super().get_route_handler()` is the route.
    In `app.routes`, only `operation_id`, `tags`, `summary`, `deprecated` and `include_in_schema` can still be set."""

    def __init__(self, path: str, endpoint: Callable, *, methods: Iterable[str] | None = None, **options: Any):
        self.path = path
        self.methods = {m.upper() for m in methods or ["GET"]}
        self.endpoint = endpoint
        self._meta = options

    @classmethod
    def _of(cls, method: str, path: str, endpoint: Callable, meta: dict, name: str) -> "APIRoute":
        """A route of an app."""
        self = object.__new__(APIRoute)
        self.path, self.methods, self.endpoint, self._meta = path, {method}, endpoint, meta
        self._name = name
        return self

    @property
    def path_format(self) -> str:
        return self.path

    @property
    def name(self) -> str:
        return self.__dict__.get("_name") or self._meta.get("name") or getattr(self.endpoint, "__name__", type(self.endpoint).__name__)

    tags = _option("tags", list)
    dependencies = _option("dependencies", list)
    responses = _option("responses", dict)
    operation_id = _option("operation_id")
    summary = _option("summary")
    deprecated = _option("deprecated")
    status_code = _option("status_code")
    response_class = _option("response_class")
    include_in_schema = _option("include_in_schema", True)

    @property
    def description(self) -> str:
        return self._meta.get("doc") or self._meta.get("description") or inspect.getdoc(self.endpoint) or ""

    @property
    def response_model(self) -> Any:
        model = self._meta.get("response_model", _MISSING)
        if model is _MISSING:
            model = _hints(self.endpoint).get("return")
            if model is not None and _holds_response(model):
                model = None
        return model

    @property
    def dependant(self) -> Dependant:
        return Dependant(self.endpoint, self.dependencies)

    def get_route_handler(self) -> Callable:
        async def route_handler(request: Any) -> Response:
            run = _RUN.get()
            if run is None:
                raise RuntimeError("this route handler works only while its route answers a request")
            return _as_response(await run())
        route_handler._salama_plain = True
        return route_handler

    def __repr__(self) -> str:
        return f"{type(self).__name__}(path={self.path!r}, name={self.name!r}, methods={sorted(self.methods)})"


class APIWebSocketRoute(WebSocketRoute):
    def __init__(self, path: str, endpoint: Callable, **options: Any):
        self.path = path
        self.endpoint = endpoint
        self._meta = options

    @property
    def name(self) -> str:
        return self._meta.get("name") or self.endpoint.__name__

    def __repr__(self) -> str:
        return f"APIWebSocketRoute(path={self.path!r}, name={self.name!r})"


class _Frontend:
    """`router.frontend(...)`: files."""

    def __init__(self, path: str, spec: tuple):
        self.path, self.spec, self.name = path, spec, None


class RouteContext:
    """A route as it is served; everything else is read from `route`."""

    def __init__(self, route: Any):
        self.route = self.original_route = route

    def __getattr__(self, name: str) -> Any:
        if name in ("route", "original_route"):
            raise AttributeError(name)
        return getattr(self.route, name)


def iter_route_contexts(routes: Iterable[Any]) -> Iterator[RouteContext]:
    for r in routes:
        yield r if isinstance(r, RouteContext) else RouteContext(r)


# runs the route of the request that a get_route_handler() function is answering
_RUN: contextvars.ContextVar = contextvars.ContextVar("salama_run_route", default=None)


def _as_response(out: Any) -> Any:
    """`out` as a response whose `body` is bytes, as a route_class expects it."""
    if isinstance(out, (StreamingResponse, ProxyStream)):
        return out
    if isinstance(out, Response) and isinstance(out._body, bytes):
        return out
    from . import salama_core
    from ._asgi import _response
    r = out if isinstance(out, Response) else _response_of(out)
    status, raw, body = salama_core.response_parts(r)
    return _response(status, raw, bytes(body), background=r.background)


def custom_handler(route_class: type | None, path: str, fn: Callable, method: str, options: dict) -> Callable | None:
    """What get_route_handler() of this class gives for a route, or None if that is the plain one."""
    if route_class is None or route_class.get_route_handler is APIRoute.get_route_handler:
        return None
    if not issubclass(route_class, APIRoute):
        raise SalamaError(f"route_class={route_class.__name__} must be a subclass of salama.routing.APIRoute")
    handler = route_class(path, fn, methods=[method], **options).get_route_handler()
    if getattr(handler, "_salama_plain", False):
        return None
    if not inspect.iscoroutinefunction(handler):
        raise SalamaError(f"{route_class.__name__}.get_route_handler() must return an `async def` function that takes the request")
    return handler


async def run_custom(handler: Callable, request: Any, run: Callable) -> Any:
    token = _RUN.set(run)
    try:
        return await handler(request)
    finally:
        _RUN.reset(token)
