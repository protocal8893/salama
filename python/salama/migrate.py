"""`salama migrate`: change the imports of a FastAPI project, and list what a person must look at.

Nothing of the project is imported or run: its files are only read. What salama has (names, options, attributes) is
asked from the installed salama itself, so this needs no list that can grow old.
"""
from __future__ import annotations

import ast
import functools
import importlib
import importlib.util
import inspect
import io
import os
import re
import tokenize
import warnings
from pathlib import Path
from typing import Any, Iterator

_HEADS = ("fastapi", "starlette")
_SKIP = {"node_modules", "site-packages", "__pycache__", "build", "dist", "venv", "env"}
_METHODS = {"get", "post", "put", "patch", "delete", "head", "options", "trace", "api_route", "add_api_route"}
# attributes that FastAPI sets on an app itself: setting one on a Salama app does nothing, reading one fails
_APP_ATTRIBUTES = {"openapi_schema", "router", "user_middleware", "middleware_stack", "root_path", "debug", "extra",
                   "exception_handlers", "redoc_url", "webhooks"}
_LIBRARIES = {"slowapi", "sqladmin", "sse_starlette", "asgi_correlation_id"}  # and every name with fastapi or starlette in it
_ASYNC_CLIENTS = {"httpx.AsyncClient", "aiohttp.ClientSession", "redis.asyncio.Redis", "redis.asyncio.from_url",
                  "redis.asyncio.Redis.from_url", "redis.asyncio.ConnectionPool.from_url", "pymongo.AsyncMongoClient",
                  "motor.motor_asyncio.AsyncIOMotorClient", "openai.AsyncOpenAI", "anthropic.AsyncAnthropic"}
# a file without any of these has nothing to change or to note
_OF_INTEREST = re.compile(rb"fastapi|starlette|salama|uvicorn|slowapi|sqladmin|asgi_correlation_id|\bsession\[|Async|aiohttp|redis", re.I)
_CHANGES = {"append", "extend", "insert", "remove", "pop", "clear", "update", "setdefault", "add", "discard", "sort", "reverse"}
_HINTS = {
    "redoc_url": "there is no ReDoc page: remove it",
    "debug": "remove it",
    "root_path": "remove it, and let the proxy keep or strip the prefix",
    "on_startup": "use lifespan=",
    "on_shutdown": "use lifespan=",
    "middleware": "use app.add_middleware()",
    "allow_origin_regex": "list the origins in allow_origins",
    "add_event_handler": "use lifespan=, or @app.on_event",
    "max_body_size": "the limit is for the whole app: Salama(max_body_bytes=...)",
}
_MISSING: Any = object()


class _File:
    def __init__(self, path: Path, shown: str, raw: bytes):
        self.path, self.shown = path, shown
        self.encoding = tokenize.detect_encoding(io.BytesIO(raw).readline)[0]
        # the positions in the syntax tree count UTF-8 bytes, without the byte order mark
        text = raw.decode(self.encoding)
        self.text = text.encode()
        self.tree = ast.parse(text, str(path))  # not the bytes: they may begin with the name of another encoding
        self.starts = [0] + [m.end() for m in re.finditer(rb"\r\n|\r|\n", self.text)]
        self.edits: dict[tuple[int, int], bytes] = {}

    def at(self, line: int, col: int) -> int:
        return self.starts[line - 1] + col

    def span(self, node: Any) -> tuple[int, int]:
        return self.at(node.lineno, node.col_offset), self.at(node.end_lineno, node.end_col_offset)

    def source(self, node: Any) -> bytes:
        a, b = self.span(node)
        return self.text[a:b]

    def changed(self) -> bytes:
        out, last = [], 0
        for (a, b), new in sorted(self.edits.items()):
            out += [self.text[last:a], new]
            last = b
        return b"".join(out) + self.text[last:]


@functools.cache
def _module(name: str) -> Any:
    """A module of salama, None if there is none. One that needs a package which is not installed is read, not imported."""
    try:
        return importlib.import_module(name)
    except ImportError:
        try:
            spec = importlib.util.find_spec(name)
        except ImportError:
            return None
        if spec is None or not spec.origin or not spec.origin.endswith(".py"):
            return None
        names: set[str] = set()
        for node in ast.parse(Path(spec.origin).read_bytes()).body:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                names.add(node.name)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                names.update(a.asname or a.name for a in node.names)
            elif isinstance(node, ast.Assign):
                names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        return type("_Unloaded", (), dict.fromkeys(names))


@functools.cache
def _find(module: str, name: str) -> tuple[str, str, Any] | None:
    """Where salama has `name` of this fastapi or starlette module: (module, name, object)."""
    if name == "FastAPI" and module in ("fastapi", "fastapi.applications"):
        name, module = "Salama", "fastapi"
    rest = module.partition(".")[2]
    if name.startswith("_") or any(p.startswith("_") for p in rest.split(".")):
        return None
    same = "salama" + (f".{rest}" if rest else "")
    sub = _module(f"{same}.{name}")
    if sub is not None:
        return same, name, sub
    for where in dict.fromkeys((same, "salama")):
        found = getattr(_module(where), name, _MISSING)
        if found is _MISSING or inspect.ismodule(found):
            continue
        # not what the top module only imports for itself, such as `Any`
        if where != same or where == "salama":
            if not str(getattr(found, "__module__", "")).startswith(("salama", "builtins")):
                continue
        return where, name, found
    return None


def _options(function: Any, *more: Any) -> set[str] | None:
    """The names of the arguments, None when they are not known."""
    out: set[str] = set()
    for f in (function, *more):
        try:
            params = inspect.signature(f).parameters.values()
        except (TypeError, ValueError):
            return None
        if not more and any(p.kind is p.VAR_KEYWORD for p in params):
            return None
        out |= {p.name for p in params}
    return out


class _Migration:
    def __init__(self, root: Path):
        self.root = root
        self.files: list[_File] = []
        self.seen = 0  # Python files
        self.notes: dict[str, list[str]] = {}  # what to look at -> the places
        self.instance: Any = None
        self.set_on_objects: set[str] = set()  # app.anything = ...
        self.taken_from: set[str] = set()  # the last part of modules of the project that others import FastAPI from

    def note(self, message: str, file: str, line: int) -> None:
        places = self.notes.setdefault(message, [])
        if (place := f"{file}:{line}") not in places:
            places.append(place)

    # -- reading the project --------------------------------------------------
    def _walk(self) -> Iterator[Path]:
        if self.root.is_file():
            yield self.root
            return
        for folder, folders, names in os.walk(self.root):
            here = Path(folder)
            folders[:] = sorted(d for d in folders if d not in _SKIP and not d.startswith(".") and not d.endswith(".egg-info")
                                and not (here / d / "pyvenv.cfg").exists())
            for n in sorted(names):
                if not (here / n).is_symlink():  # the file may be outside the project
                    yield here / n

    def run(self) -> None:
        for path in self._walk():
            shown = path.name if self.root.is_file() else path.relative_to(self.root).as_posix()
            try:
                if path.suffix == ".py":
                    raw = path.read_bytes()
                    self.seen += 1
                    if not _OF_INTEREST.search(raw):
                        self.set_on_objects.update(m.decode() for m in re.findall(rb"\.([A-Za-z_]\w*)\s*=[^=]", raw))
                        continue
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")  # about the code of the project
                        self.files.append(_File(path, shown, raw))
                elif _is_setup(path.name):
                    self._setup_file(shown, path)
            except (SyntaxError, ValueError, RecursionError) as e:
                self.note("This file could not be read as Python, so it was left alone", shown, getattr(e, "lineno", None) or 1)
            except OSError:
                self.note("This file could not be opened", shown, 1)
        for f in self.files:
            for node in ast.walk(f.tree):
                if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
                    self.set_on_objects.add(node.attr)
                elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] not in _HEADS:
                    if any(a.name == "FastAPI" for a in node.names):
                        self.taken_from.add((node.module or "__init__").split(".")[-1])
        for f in self.files:
            _Rewrite(self, f).run()

    def _setup_file(self, shown: str, path: Path) -> None:
        listed = path.name.startswith("requirements") or path.name == "pyproject.toml"
        for i, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            text = line.strip()
            if text.startswith("#"):
                continue
            if listed and re.match(r"""["']?(fastapi|starlette|uvicorn)(\[|["'\s=<>~!;,]|$)""", text):
                self.note("Dependencies: add `salama`, and remove what nothing needs any more", shown, i)
            elif re.search(r"\b(uvicorn|gunicorn|hypercorn|granian)\b|\bfastapi[\"',\s]+(run|dev)\b", text) and not listed:
                self.note("Start the server with `salama run main:app --host 0.0.0.0 --port 8000` (your own module and port)", shown, i)


def _is_setup(name: str) -> bool:
    low = name.lower()
    return (low.startswith(("dockerfile", "docker-compose", "compose.", "requirements", "makefile", "justfile", "procfile"))
            or low == "pyproject.toml" or low.endswith((".sh", ".ps1", ".bat", ".cmd", ".service")))


class _Rewrite:
    """One file."""

    def __init__(self, job: _Migration, file: _File):
        self.job, self.file = job, file
        self.bound: dict[str, Any] = {}  # name in the file -> object of salama that it is or becomes
        self.modules: dict[str, str] = {}  # name in the file -> fastapi or starlette module
        self.others: dict[str, str] = {}  # name in the file -> dotted name of anything else imported
        self.parents = {c: p for p in ast.walk(file.tree) for c in ast.iter_child_nodes(p)}
        self.keep_name = self._must_keep_name()

    def note(self, message: str, node: Any) -> None:
        self.job.note(message, self.file.shown, node.lineno)

    def run(self) -> None:
        nodes = list(ast.walk(self.file.tree))
        plain = []
        for node in nodes:
            if isinstance(node, ast.ImportFrom) and not node.level and node.module:
                self._import_from(node)
            elif isinstance(node, ast.Import):
                plain.append(node)
        self._imports(plain, nodes)
        _Checks(self, nodes).run()

    # -- the name FastAPI -----------------------------------------------------
    def _must_keep_name(self) -> bool:
        """Is `Salama as FastAPI` needed, because the name is used in a way that cannot be followed here?"""
        f = self.file
        if f.path.stem in self.job.taken_from or (f.path.stem == "__init__" and f.path.parent.name in self.job.taken_from):
            return True
        for node in ast.walk(f.tree):
            if isinstance(node, ast.Name):
                if node.id == "Salama" or (node.id == "FastAPI" and not isinstance(node.ctx, ast.Load)):
                    return True
            elif isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in ("FastAPI", "Salama"):
                return True
            elif isinstance(node, ast.arg) and node.arg in ("FastAPI", "Salama"):
                return True
            elif isinstance(node, (ast.Global, ast.Nonlocal)) and "FastAPI" in node.names:
                return True
            elif isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets):
                if any(isinstance(c, ast.Constant) and c.value == "FastAPI" for c in ast.walk(node.value)):
                    return True
        return False

    def _rename(self, old: str, new: str) -> None:
        f = self.file
        for node in ast.walk(f.tree):
            if isinstance(node, ast.Name) and node.id == old:
                f.edits[f.span(node)] = new.encode()
        for node in self._text_annotations():
            a, b = f.span(node)
            text = re.sub(rb"(?<![\w.])" + old.encode() + rb"\b", new.encode(), f.text[a:b])
            if text != f.text[a:b]:
                f.edits[a, b] = text

    def _text_annotations(self) -> Iterator[ast.Constant]:
        todo = []
        for node in ast.walk(self.file.tree):
            if isinstance(node, (ast.arg, ast.AnnAssign)):
                todo.append(node.annotation)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                todo.append(node.returns)
        while todo:
            node = todo.pop()
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                yield node
            elif isinstance(node, ast.Subscript) and ast.unparse(node.value).split(".")[-1] == "Literal":
                continue
            elif isinstance(node, ast.Subscript) and ast.unparse(node.value).split(".")[-1] == "Annotated":
                todo.append(node.slice.elts[0] if isinstance(node.slice, ast.Tuple) else node.slice)
            elif node is not None:
                todo.extend(ast.iter_child_nodes(node))

    # -- from fastapi import ... ----------------------------------------------
    def _import_from(self, node: ast.ImportFrom) -> None:
        module = node.module or ""
        head = module.split(".")[0]
        if head == "salama":  # already moved: only checked
            for a in node.names:
                found = _find(module.replace("salama", "fastapi", 1), a.name)
                if found:
                    self.bound[a.asname or a.name] = found[2]
            return
        if head not in _HEADS:
            self._library(module, node)
            if module == "uvicorn" and any(a.name in ("run", "Config", "Server") for a in node.names):
                self._uvicorn(node)
            for a in node.names:
                self.others[a.asname or a.name] = f"{module}.{a.name}"
            return
        if node.names[0].name == "*":
            self.note(f"`from {module} import *` was left alone: import the names you use from salama", node)
            return
        groups: dict[str, list[tuple[ast.alias, str]]] = {}
        left = []
        for a in node.names:
            found = _find(module, a.name)
            if found is None:
                left.append(a)
                self.note(f"`{a.name}` of {module} is not in salama: this import was left alone", a)
                continue
            where, name, self.bound[a.asname or a.name] = found
            text = name + (f" as {a.asname}" if a.asname else "")
            if name != a.name and not a.asname:
                if self.keep_name:
                    text += f" as {a.name}"
                else:
                    self._rename(a.name, name)
            groups.setdefault(where, []).append((a, text))
        if not groups:
            return
        f = self.file
        start, end = f.span(node)
        if len(groups) == 1 and not left:  # the same shape: change only the words
            (where, names), = groups.items()
            m = re.match(rb"from\s+([\w.]+)", f.text[start:end])
            if m:
                f.edits[start + m.start(1), start + m.end(1)] = where.encode()
                for a, text in names:
                    if text != a.name + (f" as {a.asname}" if a.asname else ""):
                        f.edits[f.span(a)] = text.encode()
                return
        lines = [f"from {w} import {', '.join(t for _, t in names)}" for w, names in groups.items()]
        if left:
            lines.append(f"from {module} import {', '.join(a.name + (f' as {a.asname}' if a.asname else '') for a in left)}")
        before = f.text[f.at(node.lineno, 0):start]
        comments = _comments(f.text[start:end])
        if before.strip():
            new = "; ".join(lines)
        else:
            eol = "\r\n" if b"\r\n" in f.text else "\n"
            new = (eol + before.decode()).join([*comments, *lines])
        f.edits[start, end] = new.encode()

    # -- import fastapi -------------------------------------------------------
    def _imports(self, statements: list[ast.Import], nodes: list[Any]) -> None:
        ours: dict[str, list[tuple[ast.alias, ast.Import]]] = {}
        for node in statements:
            for a in node.names:
                head = a.name.split(".")[0]
                if head in _HEADS:
                    ours.setdefault(a.asname or head, []).append((a, node))
                else:
                    self._library(a.name, node)
                    self.others[a.asname or head] = a.name if a.asname else head
        for name, aliases in ours.items():
            self._plain_import(name, aliases, nodes)

    def _plain_import(self, name: str, aliases: list[tuple[ast.alias, ast.Import]], nodes: list[Any]) -> None:
        f = self.file
        alias, statement = aliases[0]
        module = alias.name if alias.asname else alias.name.split(".")[0]
        edits: dict[tuple[int, int], bytes] = {}
        needed: set[str] = set()
        bad = False
        for node in nodes:
            if isinstance(node, ast.arg) and node.arg == name or isinstance(node, ast.Name) and node.id == name and (
                    not isinstance(node.ctx, ast.Load)):
                self.note(f"`{name}` is also another name in this file, so `import {alias.name}` was left alone", node)
                return
            if not isinstance(node, ast.Name) or node.id != name:
                continue
            where, top = module, node
            found = None
            while isinstance(parent := self.parents.get(top), ast.Attribute):
                top = parent
                found = _find(where, top.attr)
                if found is None or not (inspect.ismodule(found[2]) or getattr(found[2], "__name__", "") == "_Unloaded"):
                    break
                where += f".{top.attr}"
            here = "salama" + where[len(where.split(".")[0]):]
            if found is None or here not in (found[0], f"{found[0]}.{found[1]}"):
                bad = True
                what = ast.unparse(top)
                self.note(f"`{what}` has no counterpart at the same place in salama: `import {alias.name}` was left alone", node)
                continue
            if here.count("."):
                needed.add(here)
            if not alias.asname:
                edits[f.span(node)] = b"salama"
            if isinstance(top, ast.Attribute) and top.attr == "FastAPI":
                end = f.span(top)[1]
                edits[end - len("FastAPI"), end] = b"Salama"
        for a, node in aliases:
            target = "salama" + a.name[len(a.name.split(".")[0]):]
            if _module(target) is None:
                self.note(f"`{a.name}` is not in salama: this import was left alone", node)
                bad = True
        if bad:
            return
        for i, (a, _) in enumerate(aliases):
            target = "salama" + a.name[len(a.name.split(".")[0]):]
            names = [target]
            if i == 0 and not alias.asname:  # fastapi imports its modules by itself
                names += sorted(needed - {"salama" + x.name[len(x.name.split(".")[0]):] for x, _ in aliases})
            edits[f.span(a)] = (", ".join(names) + (f" as {a.asname}" if a.asname else "")).encode()
        f.edits.update(edits)
        self.modules[name] = module
        if not alias.asname:
            for node in self._text_annotations():
                a, b = f.span(node)
                text = re.sub(rb"(?<![\w.])" + name.encode() + rb"\.", b"salama.", f.text[a:b]).replace(b"salama.FastAPI", b"salama.Salama")
                if text != f.text[a:b]:
                    f.edits[a, b] = text

    # -- what other libraries need --------------------------------------------
    def _library(self, module: str, node: Any) -> None:
        top = module.split(".")[0]
        if top in _LIBRARIES or "fastapi" in module.lower() or "starlette" in module.lower():
            self.note(f"`{module}` is made for FastAPI or Starlette: it may not work with salama, so try it or replace it", node)

    def _uvicorn(self, node: Any) -> None:
        self.note('salama is its own server: `app.run("0.0.0.0", 8000)` in place of uvicorn, or `salama run main:app`', node)

    def meaning(self, node: Any) -> Any:
        """The object of salama that an expression names, or None."""
        if isinstance(node, ast.Name):
            return self.bound.get(node.id)
        parts = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if parts and isinstance(node, ast.Name) and node.id in self.modules:
            where = ".".join([self.modules[node.id], *reversed(parts[1:])])
            found = _find(where, parts[0])
            return found and found[2]
        return None

    def dotted(self, node: Any) -> str:
        parts = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if isinstance(node, ast.Name) and node.id in self.others:
            return ".".join([self.others[node.id], *reversed(parts)])
        return ""


def _comments(source: bytes) -> list[str]:
    try:
        return [t.string for t in tokenize.tokenize(io.BytesIO(source).readline) if t.type == tokenize.COMMENT]
    except (tokenize.TokenError, SyntaxError):
        return []


class _Checks:
    """What works in FastAPI and not in salama, or not in the same way."""

    def __init__(self, rewrite: _Rewrite, nodes: list[Any]):
        import salama

        self.s, self.r, self.nodes, self.note = salama, rewrite, nodes, rewrite.note
        self.objects: dict[str, type | None] = {}  # variable -> its class; None: it has had several

    def run(self) -> None:
        s = self.s
        classes = [c for c in (s.Salama, s.APIRouter) if isinstance(c, type)]
        for node in self.nodes:
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                kind = self.r.meaning(node.value.func) if isinstance(node.value, ast.Call) else None
                for t in node.targets if isinstance(node, ast.Assign) else [node.target]:
                    if isinstance(t, ast.Name):
                        kind = kind if kind in classes else None
                        self.objects[t.id] = kind if self.objects.get(t.id, kind) is kind else None
        for node in self.nodes:
            if isinstance(node, ast.Call):
                self._call(node)
            elif isinstance(node, ast.Attribute):
                self._attribute(node, self.objects)
                if self.r.dotted(node) in ("uvicorn.run", "uvicorn.Config", "uvicorn.Server"):
                    self.r._uvicorn(node)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self._parameters(node)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if re.fullmatch(r"(fastapi|starlette)(\.\w+)+", node.value) and self.r.file.span(node) not in self.r.file.edits:
                    self.note("A name of FastAPI in a string (for a mock or a log, perhaps): change it by hand", node)
            elif isinstance(node, ast.Subscript) and not isinstance(node.ctx, ast.Load):
                self._session(node.value, node)
        for node in self.r.file.tree.body:
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Call):
                name = self.r.dotted(node.value.func)
                if name in _ASYNC_CLIENTS:
                    self.note(f"`{name}` at the top of a module belongs to one event loop: make it in the lifespan "
                              "(only Python 3.14t runs several loops)", node)

    def _unknown(self, call: ast.Call, allowed: set[str] | None, what: str) -> None:
        for k in call.keywords:
            if allowed is not None and k.arg and k.arg not in allowed:
                hint = _HINTS.get(k.arg)
                self.note(f"{what} has no option `{k.arg}=`" + (f": {hint}" if hint else ""), k.value)

    def _call(self, node: ast.Call) -> None:
        s = self.s
        target = self.r.meaning(node.func)
        if target is not None and callable(target) and not inspect.ismodule(target):
            more = (s.Query,) if target in (s.Body, s.Form, s.File) else ()
            self._unknown(node, _options(target, *more), f"{getattr(target, '__name__', 'it')}()")
        if not isinstance(node.func, ast.Attribute):
            return
        name = node.func.attr
        owner = self.objects.get(node.func.value.id) if isinstance(node.func.value, ast.Name) else None
        if owner is not None and name in _METHODS:
            self._unknown(node, (_options(s.Salama.route) or set()) | {"path", "endpoint", "methods"}, f"A route (`.{name}()`)")
        elif owner is not None and name == "websocket":
            self._unknown(node, _options(s.Salama.websocket), "A WebSocket route")
        elif owner is not None and name == "include_router":
            self._unknown(node, _options(s.Salama.include_router), "include_router()")
        elif name == "add_middleware" and node.args:
            self._middleware(node)
        if name in _CHANGES and isinstance(node.func.value, ast.Subscript):
            self._session(node.func.value, node)

    def _middleware(self, node: ast.Call) -> None:
        kind = getattr(self.r.meaning(node.args[0]), "__salama_middleware__", None)
        if kind == "cors":
            self._unknown(node, _options(self.s.Salama.add_cors), "CORSMiddleware")
            values = {k.arg: k.value for k in node.keywords}
            origins, login = values.get("allow_origins"), values.get("allow_credentials")
            if isinstance(login, ast.Constant) and login.value is True and isinstance(origins, (ast.List, ast.Tuple)) and any(
                    isinstance(e, ast.Constant) and e.value == "*" for e in origins.elts):
                self.note('CORS: allow_origins=["*"] with allow_credentials=True is refused, because any website could read '
                          "the answers of a logged-in user: list the origins", node)
        elif kind == "session":
            self._unknown(node, _options(self.r.meaning(node.args[0])), "SessionMiddleware")
        elif kind == "hosts":
            self._unknown(node, {"allowed_hosts", "www_redirect"}, "TrustedHostMiddleware")

    def _session(self, value: Any, node: Any) -> None:
        """session["cart"].append(3), session["a"]["b"] = 1"""
        if isinstance(value, ast.Subscript) and isinstance(value.value, ast.Attribute) and value.value.attr == "session" and (
                isinstance(value.value.value, ast.Name) and value.value.value.id in ("request", "req", "websocket", "ws")):
            self.note("After a change inside a session value, call `request.session.mark_modified()`", node)

    def _attribute(self, node: ast.Attribute, objects: dict) -> None:
        kind = objects.get(node.value.id) if isinstance(node.value, ast.Name) else None
        if kind is None or node.attr.startswith("__"):
            return
        if kind is self.s.Salama:
            if self.r.job.instance is None:
                self.r.job.instance = kind()
            known = hasattr(self.r.job.instance, node.attr)
        else:
            known = hasattr(kind, node.attr) or kind is self.s.APIRouter and hasattr(kind(), node.attr)
        if known or (node.attr in self.r.job.set_on_objects and node.attr not in _APP_ATTRIBUTES):
            return
        hint = _HINTS.get(node.attr)
        self.note(f"`{kind.__name__}` has no `.{node.attr}`" + (f": {hint}" if hint else ""), node)

    def _parameters(self, node: Any) -> None:
        """request.something in a function that takes `request: Request`."""
        kinds = {}
        for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            kind = self.r.meaning(a.annotation) if a.annotation is not None else None
            if kind in (self.s.Request, self.s.WebSocket, self.s.Salama, self.s.APIRouter):
                kinds[a.arg] = kind
        if kinds:
            for n in ast.walk(node):
                if isinstance(n, ast.Attribute):
                    self._attribute(n, kinds)


def migrate(target: str, write: bool = False) -> int:
    """Print the changes and the notes; change the files only with `write`. Returns an exit code."""
    root = Path(target)
    if not root.exists():
        print(f"error: '{target}' does not exist")
        return 2
    job = _Migration(root)
    job.run()
    done = []
    for f in job.files:
        if not f.edits:
            continue
        new = f.changed()
        try:
            ast.parse(new.decode())
            raw = new.decode().encode(f.encoding)
        except (SyntaxError, ValueError):  # never leave a broken file behind
            job.note("This file could not be changed safely, so it was left alone: change its imports by hand", f.shown, 1)
            continue
        done.append((f, new, raw))
    for f, new, raw in done:
        print(f"\n{f.shown}")
        _show(f.text, new)
        if write:
            f.path.write_bytes(raw)
    if job.notes:
        print("\nLook at these by hand:")
        for message, places in sorted(job.notes.items(), key=lambda x: (-len(x[1]), x[0])):
            print(f"\n- {message}")
            for p in places[:8]:
                print(f"    {p}")
            if len(places) > 8:
                print(f"    ... and {len(places) - 8} more")
    count = f"{len(done)} file{'' if len(done) == 1 else 's'}"
    print()
    if not job.seen:
        print(f"No Python files in '{target}'.")
    elif not done:
        print("No imports to change.")
    elif write:
        print(f"Changed {count}. Run your tests next.")
    else:
        print(f"Nothing was changed yet. To change {count}, commit or copy your project first, then run:\n"
              f"  salama migrate {_quoted(target)} --write")
    print("What else differs from FastAPI: https://github.com/protocal8893/salama/blob/main/docs/migrate-from-fastapi.md#3-what-differs")
    return 0


def _quoted(name: str) -> str:
    return f'"{name}"' if " " in name else name


def _show(old: bytes, new: bytes) -> None:
    import difflib

    a, b = old.decode().splitlines(), new.decode().splitlines()
    for line in list(difflib.unified_diff(a, b, n=0, lineterm=""))[2:]:
        if line.startswith("@@"):
            first = re.match(r"@@ -(\d+)", line)
            print(f"  line {first[1] if first else '?'}")
        else:
            print(f"    {line[0]} {line[1:]}")
