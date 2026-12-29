"""As `fastapi.staticfiles`: `app.mount("/static", StaticFiles(directory="static"))`. Files are served by Rust, except
those of a subclass with its own `get_response()`: that runs in Python for every file."""
import asyncio
import email.utils
import hashlib
import os
import stat
from pathlib import Path
from typing import Any

from . import FileResponse, HTTPException, RedirectResponse, Response
from .datastructures import URL

__all__ = ["StaticFiles"]


class StaticFiles:
    def __init__(self, directory, html: bool = False, check_dir: bool = True):
        # relative to the current folder, as in FastAPI (mount_static: to the calling file)
        self.directory = directory
        self.html = html
        self._salama_folder = str(Path(directory).absolute())

    def _find(self, path: str) -> tuple[str, os.stat_result] | None:
        """The file or folder `path` in the directory; None if there is none, or if it is outside."""
        root = os.path.realpath(self._salama_folder)
        try:
            full = os.path.realpath(os.path.join(root, path))
            if os.path.commonpath([full, root]) != root:
                return None
            return full, os.stat(full)
        except (OSError, ValueError):  # not there, another drive, a null byte
            return None

    async def get_response(self, path: str, scope: Any) -> Response:
        """The answer for a file, `path` relative to the directory. Override it to change what is sent."""
        if scope["method"] not in ("GET", "HEAD"):
            raise HTTPException(405)
        return await asyncio.to_thread(self._respond, path, scope)

    def _respond(self, path: str, scope: Any) -> Response:
        if not all(map(_served, path.replace("\\", "/").split("/"))):
            raise HTTPException(404)
        found = self._find(path)
        if found is not None and stat.S_ISREG(found[1].st_mode):
            return self._file(*found, scope)
        if self.html:
            if found is not None and stat.S_ISDIR(found[1].st_mode):
                index = self._find(os.path.join(path, "index.html"))
                if index is not None and stat.S_ISREG(index[1].st_mode):
                    if scope["path"].endswith("/"):
                        return self._file(*index, scope)
                    return RedirectResponse(str(_url(scope)))
            missing = self._find("404.html")
            if missing is not None and stat.S_ISREG(missing[1].st_mode):
                return FileResponse(missing[0], 404)
        raise HTTPException(404)

    @staticmethod
    def _file(full: str, info: os.stat_result, scope: Any) -> Response:
        etag = '"' + hashlib.sha256(f"{info.st_mtime_ns}-{info.st_size}".encode()).hexdigest()[:32] + '"'
        headers = {"etag": etag, "last-modified": email.utils.formatdate(info.st_mtime, usegmt=True)}
        sent = {bytes(k).lower(): bytes(v).decode("latin-1") for k, v in scope.get("headers", ())}
        known = sent.get(b"if-none-match")
        if known is not None:
            same = etag in [t.strip().removeprefix("W/") for t in known.split(",")]
        else:
            since = email.utils.parsedate_to_datetime(s) if _is_date(s := sent.get(b"if-modified-since", "")) else None
            same = since is not None and since.timestamp() >= int(info.st_mtime)
        if same:
            return Response(status_code=304, headers=headers)
        return FileResponse(full, headers=headers)


def _served(part: str) -> bool:
    """As in Rust: never hidden files (.env, .git), `..`, or names that Windows silently changes (`a.css.`, `a.css::$DATA`)."""
    if part in ("", ".", ".well-known"):
        return True
    return not (part.startswith(".") or part.endswith((".", " ")) or ":" in part or "\0" in part)


def _is_date(text: str) -> bool:
    return email.utils.parsedate_tz(text) is not None


def _url(scope: Any) -> URL:
    """The URL of the request, with a slash at the end of its path."""
    host = next((bytes(v).decode("latin-1") for k, v in scope.get("headers", ()) if bytes(k).lower() == b"host"), "")
    query = scope.get("query_string", b"").decode("latin-1")
    path = scope["path"] + "/" + (f"?{query}" if query else "")
    return URL(f"{scope.get('scheme', 'http')}://{host}{path}" if host else path)
