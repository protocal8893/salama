"""As `starlette.datastructures`: `request.url`, `request.client`, `request.state` and `app.state`."""
import asyncio
import contextvars
from collections.abc import Iterable, Mapping
from typing import Any, NamedTuple
from urllib.parse import SplitResult, parse_qsl, urlencode, urlsplit

__all__ = ["URL", "Address", "FormData", "Headers", "QueryParams", "State", "URLPath", "UploadFile"]


def __getattr__(name: str) -> Any:
    if name in ("FormData", "UploadFile"):
        import salama
        return getattr(salama, name)
    raise AttributeError(f"module 'salama.datastructures' has no attribute {name!r}")


class Address(NamedTuple):
    host: str
    port: int


class URL:
    """A URL and its parts: `scheme`, `netloc`, `hostname`, `port`, `path`, `query`, `fragment`. `str(url)` is
    the whole; the methods return a changed copy. `path` is as it was sent, so `%20` stays `%20`."""

    def __init__(self, url: str = "", **components: Any):
        self._url = str(URL(url).replace(**components)) if components else str(url)

    @property
    def components(self) -> SplitResult:
        return urlsplit(self._url)

    def __getattr__(self, name: str) -> Any:
        if name in ("scheme", "netloc", "path", "query", "fragment", "username", "password", "hostname", "port"):
            return getattr(self.components, name)
        raise AttributeError(f"'URL' object has no attribute {name!r}")

    @property
    def is_secure(self) -> bool:
        return self.scheme in ("https", "wss")

    def replace(self, **kw: Any) -> "URL":
        """`url.replace(scheme="https", port=None, path="/other")`"""
        c = self.components
        if kw.keys() & {"username", "password", "hostname", "port"}:
            user, password = kw.pop("username", c.username), kw.pop("password", c.password)
            host, port = kw.pop("hostname", c.hostname) or "", kw.pop("port", c.port)
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            login = "" if user is None else f"{user}@" if password is None else f"{user}:{password}@"
            kw["netloc"] = login + host + ("" if port is None else f":{port}")
        return URL(c._replace(**kw).geturl())

    def _pairs(self) -> list[tuple[str, str]]:
        return parse_qsl(self.query, keep_blank_values=True)

    def include_query_params(self, **params: Any) -> "URL":
        """Set these, keep the others: `request.url.include_query_params(page=2)`"""
        kept = [(k, v) for k, v in self._pairs() if k not in params]
        return self.replace(query=urlencode([*kept, *((k, str(v)) for k, v in params.items())]))

    def replace_query_params(self, **params: Any) -> "URL":
        return self.replace(query=urlencode([(k, str(v)) for k, v in params.items()]))

    def remove_query_params(self, keys: str | Iterable[str]) -> "URL":
        keys = {keys} if isinstance(keys, str) else set(keys)
        return self.replace(query=urlencode([(k, v) for k, v in self._pairs() if k not in keys]))

    def __str__(self) -> str:
        return self._url

    def __eq__(self, other: Any) -> bool:
        return str(self) == str(other)

    def __hash__(self) -> int:
        return hash(self._url)

    def __repr__(self) -> str:
        url = self.replace(password="********") if self.password else self
        return f"URL({str(url)!r})"


class URLPath(str):
    """What `app.url_path_for()` returns: the path, and whether it is a "websocket" one."""

    protocol: str

    def __new__(cls, path: str, protocol: str = "http") -> "URLPath":
        self = super().__new__(cls, path)
        self.protocol = protocol
        return self

    def make_absolute_url(self, base_url: str | URL) -> URL:
        base = URL(str(base_url))
        scheme = ("ws" if self.protocol == "websocket" else "http") + ("s" if base.is_secure else "")
        return URL(f"{scheme}://{base.netloc}{base.path.rstrip('/')}{self}")


def _ready(tp: type) -> type:
    """`tp`, but `await value` gives the value: `data = await request.json()` and `data = request.json()`
    are then the same."""
    def __await__(self):
        return self
        yield

    return type(tp.__name__, (tp,), {"__await__": __await__, "__reduce__": lambda self: (tp, (tp(self),)), "__module__": __name__})


_READY = {tp: _ready(tp) for tp in (dict, list, str, int, float)}


def awaitable(value: Any) -> Any:
    tp = _READY.get(type(value))
    return value if tp is None else tp(value)  # None, True and False cannot be awaited


class Body(_ready(bytes)):
    """`request.body`, or `await request.body()`."""

    def __call__(self) -> "Body":
        return self


class Headers(dict):
    """Headers of a request or a response: a dict where `h["X-Token"]` and `h["x-token"]` are the same.
    The names are kept in lower case."""

    def __init__(self, headers: Any = None):
        super().__init__()
        self.update(headers or {})

    @classmethod
    def _lower(cls, headers: dict) -> "Headers":
        out = cls.__new__(cls)
        dict.update(out, headers)
        return out

    def __getitem__(self, name: str) -> str:
        return dict.__getitem__(self, name.lower())

    def __setitem__(self, name: str, value: str) -> None:
        dict.__setitem__(self, name.lower(), value)

    def __delitem__(self, name: str) -> None:
        dict.__delitem__(self, name.lower())

    def __contains__(self, name: Any) -> bool:
        return isinstance(name, str) and dict.__contains__(self, name.lower())

    def get(self, name: str, default: Any = None) -> Any:
        return dict.get(self, name.lower(), default)

    def pop(self, name: str, *default: Any) -> Any:
        return dict.pop(self, name.lower(), *default)

    def setdefault(self, name: str, default: Any = None) -> Any:
        return dict.setdefault(self, name.lower(), default)

    def append(self, name: str, value: str) -> None:
        """Add to the value there is, after a comma."""
        self[name] = f"{self[name]}, {value}" if name in self else value

    def update(self, headers: Any = (), /, **more: str) -> None:
        for k, v in dict(headers, **more).items():
            self[k] = v

    def copy(self) -> "Headers":
        return Headers._lower(self)

    def __reduce__(self) -> tuple:
        return Headers, (dict(self),)


class QueryParams(dict):
    """`request.query_params`: {name: last value}; `getlist(name)` has all of them. `str()` is a query string."""

    def __init__(self, query: Any = ""):
        pairs = (parse_qsl(query.lstrip("?"), keep_blank_values=True) if isinstance(query, str)
                 else list(query.items() if isinstance(query, Mapping) else query))
        super().__init__(pairs)
        self._pairs = pairs

    def getlist(self, name: str) -> list[str]:
        return [v for k, v in self._pairs if k == name]

    def multi_items(self) -> list[tuple[str, str]]:
        return list(self._pairs)

    def __str__(self) -> str:
        return urlencode(self._pairs)

    def __reduce__(self) -> tuple:
        return QueryParams, (self._pairs,)


class State:
    """Attributes of your own: `request.state.user = user`, also `state["user"]`."""

    def __init__(self, state: Mapping[str, Any] | None = None):
        object.__setattr__(self, "_state", dict(state or {}))

    def _find(self, name: str) -> Any:
        return self._state[name]

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):  # copy and pickle look for these before _state exists
            raise AttributeError(name)
        try:
            return self._find(name)
        except KeyError:
            raise AttributeError(f"nothing was stored as state.{name} (there is: "
                                 f"{', '.join(self._state) or 'nothing'})") from None

    def __setattr__(self, name: str, value: Any) -> None:
        self._state[name] = value

    def __delattr__(self, name: str) -> None:
        try:
            del self._state[name]
        except KeyError:
            raise AttributeError(name) from None

    def __getitem__(self, name: str) -> Any:
        return self._find(name)

    def __setitem__(self, name: str, value: Any) -> None:
        setattr(self, name, value)

    def __delitem__(self, name: str) -> None:
        del self._state[name]

    def __contains__(self, name: str) -> bool:
        return name in self._state

    def __iter__(self):
        return iter(self._state)

    def __len__(self) -> int:
        return len(self._state)

    def __repr__(self) -> str:
        return f"State({', '.join(self._state)})"


# the event loop whose startup code (lifespan, on_loop_startup) is running here
_STARTING: contextvars.ContextVar = contextvars.ContextVar("salama_starting", default=None)


class AppState(State):
    """`app.state`. The lifespan runs once on every event loop, so what it stores (`app.state.pool = ...`)
    is kept per loop: each handler gets the one of the loop it runs on. Everything else is shared."""

    def __init__(self) -> None:
        super().__init__()
        object.__setattr__(self, "_loops", {})  # event loop -> {name: value}

    def _find(self, name: str) -> Any:
        if self._loops:
            mine = self._loops.get(asyncio._get_running_loop())
            if mine is not None and name in mine:
                return mine[name]
        return self._state[name]

    def __setattr__(self, name: str, value: Any) -> None:
        loop = _STARTING.get()
        if loop is not None:
            first = next(iter(self._loops), loop) is loop
            if first or not any(name in mine for mine in self._loops.values()):
                self._state[name] = value  # for `def` handlers, which run on no loop
            self._loops.setdefault(loop, {})[name] = value
            return
        self._forget(name)
        self._state[name] = value

    def _forget(self, name: str) -> None:
        for mine in list(self._loops.values()):
            mine.pop(name, None)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        self._forget(name)

    def __delitem__(self, name: str) -> None:
        super().__delitem__(name)
        self._forget(name)

    def _loop_closed(self, loop: Any) -> None:
        self._loops.pop(loop, None)
