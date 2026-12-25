"""Jinja2 pages, as in FastAPI (needs `pip install jinja2`):

    templates = Jinja2Templates(directory="templates")

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request):
        return templates.TemplateResponse(request, "home.html", {"name": "Ann"})

Templates see `request` and `url_for("route_name", id=5)`. Values are escaped in .html and .xml files.
"""
from __future__ import annotations

from typing import Any, Callable, Mapping

try:
    import jinja2
except ImportError as e:  # pragma: no cover
    raise ImportError("salama.templating needs jinja2: pip install jinja2") from e

from . import HTMLResponse

__all__ = ["Jinja2Templates"]


@jinja2.pass_context
def _url_for(context: Any, name: str, /, **path_params: Any) -> Any:
    return context["request"].url_for(name, **path_params)


class _TemplateResponse(HTMLResponse):
    def __init__(self, template: Any, context: dict, *args: Any, **kw: Any):
        self.template, self.context = template, context
        super().__init__(template.render(context), *args, **kw)


class Jinja2Templates:
    def __init__(self, directory: Any = None, *, context_processors: list[Callable[[Any], dict]] | None = None,
                 env: Any = None):
        """`directory`: a folder or a list of them. `env`: a jinja2.Environment of your own instead.
        `context_processors`: functions `(request) -> dict` whose values every template gets."""
        if (directory is None) == (env is None):
            raise ValueError("Jinja2Templates needs either directory= or env=")
        self.context_processors = list(context_processors or [])
        self.env = env or jinja2.Environment(loader=jinja2.FileSystemLoader(directory), autoescape=jinja2.select_autoescape())
        self.env.globals.setdefault("url_for", _url_for)

    def get_template(self, name: str) -> Any:
        return self.env.get_template(name)

    def TemplateResponse(self, request: Any, name: str, context: dict | None = None, status_code: int = 200,
                         headers: Mapping[str, str] | None = None, media_type: str | None = None,
                         background: Any = None) -> _TemplateResponse:
        if isinstance(request, str):
            raise TypeError(f"TemplateResponse({request!r}, ...): the request goes first: TemplateResponse(request, {request!r}, {{...}})")
        context = dict(context or {})
        context.setdefault("request", request)
        for more in self.context_processors:
            context.update(more(request))
        return _TemplateResponse(self.get_template(name), context, status_code, headers, media_type, background=background)
