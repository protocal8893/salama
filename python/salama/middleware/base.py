"""As `starlette.middleware.base`."""
from collections.abc import Awaitable, Callable
from typing import Any

from .. import Request, Response

__all__ = ["BaseHTTPMiddleware", "RequestResponseEndpoint"]

RequestResponseEndpoint = Callable[[Request], Awaitable[Response]]


class BaseHTTPMiddleware:
    """A middleware as a class, for `app.add_middleware(MyMiddleware, option=...)`:

        class Timer(BaseHTTPMiddleware):
            async def dispatch(self, request, call_next):
                response = await call_next(request)
                response.headers["x-timer"] = "1"
                return response
    """
    __salama_middleware__ = "http"

    def __init__(self, app: Any, dispatch: Callable | None = None):
        self.app = app
        if dispatch is not None:
            self.dispatch = dispatch

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        raise NotImplementedError(f"{type(self).__name__} needs `async def dispatch(self, request, call_next)`")
