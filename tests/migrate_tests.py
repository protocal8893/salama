"""`salama migrate` on small files: (name, before, after, words that the notes must have). after=None: unchanged."""
from __future__ import annotations

import contextlib
import io
import tempfile
from pathlib import Path

CASES = [
    ("plain", "from fastapi import FastAPI, Depends\n\napp = FastAPI(title='x')\n",
     "from salama import Salama, Depends\n\napp = Salama(title='x')\n", []),
    ("comments and shape stay", "from fastapi import (  # one\n    FastAPI,  # two\n    Query,\n)\nfrom fastapi.responses import JSONResponse  # noqa\napp: FastAPI = FastAPI()\n",
     "from salama import (  # one\n    Salama,  # two\n    Query,\n)\nfrom salama.responses import JSONResponse  # noqa\napp: Salama = Salama()\n", []),
    ("as", "from fastapi import FastAPI as F, Path as P\napp = F()\n", "from salama import Salama as F, Path as P\napp = F()\n", []),
    ("Thai text and Windows line ends", "# ไทย\r\nfrom fastapi import FastAPI\r\napp = FastAPI(title='ร้าน'); b = FastAPI(title='ชา')\r\n",
     "# ไทย\r\nfrom salama import Salama\r\napp = Salama(title='ร้าน'); b = Salama(title='ชา')\r\n", []),
    ("annotations in quotes", 'from typing import Literal\nfrom fastapi import FastAPI\ndef f(a: "FastAPI", b: "list[FastAPI] | None", c: Literal["FastAPI"]) -> "FastAPI": return "FastAPI"\n',
     'from typing import Literal\nfrom salama import Salama\ndef f(a: "Salama", b: "list[Salama] | None", c: Literal["FastAPI"]) -> "Salama": return "FastAPI"\n', []),
    ("import fastapi", "import os, fastapi\napp = fastapi.FastAPI()\nx: 'fastapi.Request'\n@app.get('/', status_code=fastapi.status.HTTP_200_OK)\ndef f(r: fastapi.Request): return os.name\n",
     "import os, salama, salama.status\napp = salama.Salama()\nx: 'salama.Request'\n@app.get('/', status_code=salama.status.HTTP_200_OK)\ndef f(r: salama.Request): return os.name\n", []),
    ("import module as", "import fastapi.responses as r\nimport starlette.status as st\nx = r.JSONResponse({}, st.HTTP_200_OK)\n",
     "import salama.responses as r\nimport salama.status as st\nx = r.JSONResponse({}, st.HTTP_200_OK)\n", []),
    ("starlette", "from starlette.middleware.base import BaseHTTPMiddleware\nfrom starlette import status\nfrom starlette.websockets import WebSocket, WebSocketDisconnect\n",
     "from salama.middleware.base import BaseHTTPMiddleware\nfrom salama import status\nfrom salama import WebSocket, WebSocketDisconnect\n", []),
    ("one name is missing", "if True:\n    from fastapi.responses import JSONResponse, NoSuchResponse  # keep\n",
     "if True:\n    from salama.responses import JSONResponse\n    from fastapi.responses import NoSuchResponse  # keep\n", ["`NoSuchResponse` of fastapi.responses is not in salama"]),
    ("a split after a semicolon", "x = 1; from fastapi.responses import JSONResponse, NoSuchResponse; y = 2\n",
     "x = 1; from salama.responses import JSONResponse; from fastapi.responses import NoSuchResponse; y = 2\n", ["NoSuchResponse"]),
    ("a comment inside a split", "from fastapi.responses import (\n    JSONResponse,  # why\n    NoSuchResponse,\n)\n",
     "# why\nfrom salama.responses import JSONResponse\nfrom fastapi.responses import NoSuchResponse\n", ["NoSuchResponse"]),
    ("nothing to change to", "from starlette.applications import Starlette\nfrom fastapi.utils import generate_unique_id\nfrom fastapi.responses import *\nfrom fastapi import Any\n",
     None, ["`Starlette`", "`generate_unique_id`", "import *`", "`Any`"]),
    ("the module is used in a way that is not known", "import fastapi\nprint(fastapi)\nfastapi.FastAPI()\n", None, ["`fastapi` has no counterpart"]),
    ("the name means two things", "from fastapi import FastAPI\nclass Salama: pass\napp = FastAPI()\n",
     "from salama import Salama as FastAPI\nclass Salama: pass\napp = FastAPI()\n", []),
    ("__all__", "from fastapi import FastAPI\n__all__ = ['FastAPI']\n", "from salama import Salama as FastAPI\n__all__ = ['FastAPI']\n", []),
    ("already moved", "from salama import Salama\napp = Salama(redoc_url=None)\n", None, ["`redoc_url=`: there is no ReDoc page"]),
    ("no FastAPI here", "import json\nFastAPI = 1\n", None, None),
    ("options", """from fastapi import FastAPI, APIRouter, Query, Form
from fastapi.middleware.cors import CORSMiddleware
app = FastAPI(redoc_url=None, root_path="/x", title="t")
r = APIRouter(prefix="/a", nope=1)
@r.get("/", openapi_extra={}, tags=["a"])
def f(a: int = Query(1, ge=1), b: str = Form("", max_length=3, nope2=1)): pass
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True, allow_origin_regex="x")
app.include_router(r, prefix="/b")
""", ..., ["Salama() has no option `redoc_url=`", "`root_path=`", "APIRouter() has no option `nope=`", "`openapi_extra=`", "Form() has no option `nope2=`",
            "CORSMiddleware has no option `allow_origin_regex=`", "is refused", "!`ge=`", "!`max_length=`", "!`tags=`", "!`prefix=`"]),
    ("attributes", """from fastapi import FastAPI, Request
app = FastAPI()
app.mine = 1
print(app.mine, app.title, app.state, app.routes)
if app.openapi_schema: app.openapi_schema = {}
app.add_event_handler("startup", print)
async def f(request: Request):
    request.session["cart"].append(1)
    request.session["a"]["b"] = 1
    request.session["a"] = 1
    return request.url.path, request.nothing
""", ..., ["`Salama` has no `.openapi_schema`", "`.add_event_handler`: use lifespan=", "`Request` has no `.nothing`", "mark_modified",
            "!`.mine`", "!`.title`", "!`.state`", "!`.url`", "!main.py:10"]),
    ("other libraries", """import httpx, uvicorn
from slowapi import Limiter
from fastapi_users import FastAPIUsers
client = httpx.AsyncClient()
def main():
    c = httpx.AsyncClient()
    uvicorn.run("main:app")
patch("fastapi.routing.x")
""", None, ["`slowapi` is made for", "`fastapi_users` is made for", "`httpx.AsyncClient` at the top", "its own server", "in a string", "!main.py:6"]),
]


def migrate_tests(check) -> None:
    from salama.migrate import migrate

    def run(path, write=False):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = migrate(str(path), write)
        return code, out.getvalue()

    for name, before, after, notes in CASES:
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "main.py"
            f.write_bytes(before.encode())
            _, shown = run(d)
            check(f"migrate: {name}: only shown", f.read_bytes().decode(), before)
            run(d, True)
            got = f.read_bytes().decode()
            if after is not ...:
                check(f"migrate: {name}", got, before if after is None else after)
            part = shown.partition("Look at these by hand:")[2]
            wrong = [n for n in notes or () if (n[1:] in part if n[0] == "!" else n not in part)]
            check(f"migrate: {name}: notes", [wrong, bool(part)], [[], bool(notes)])
            run(d, True)
            check(f"migrate: {name}: a second time changes nothing", f.read_bytes().decode(), got)

    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        files = {
            "app/__init__.py": "",
            "app/core.py": "from fastapi import FastAPI\n",  # others take the name from here
            "app/main.py": "from .core import FastAPI\napp = FastAPI()\n",
            "app/bad.py": "from fastapi import FastAPI\ndef (:\n",
            ".venv/x.py": "import fastapi\n", "env2/pyvenv.cfg": "", "env2/x.py": "import fastapi\n", "node_modules/x.py": "import fastapi\n",
            "requirements.txt": "# fastapi\nfastapi[all]==0.1\nfastapi-users\n", "pyproject.toml": 'dependencies = [\n  "uvicorn>=1",\n]\n',
            "Dockerfile": 'FROM python\nCMD ["uvicorn", "app.main:app"]\n', "run.sh": "fastapi run app/main.py\n", "Dockerfile.dev": 'CMD ["fastapi", "run", "x.py"]\n',
        }
        for n, text in files.items():
            (root / n).parent.mkdir(parents=True, exist_ok=True)
            (root / n).write_text(text, encoding="utf-8", newline="\n")
        latin = root / "app" / "latin.py"
        latin.write_bytes("# -*- coding: latin-1 -*-\nfrom fastapi import FastAPI\nx = 'é'; app = FastAPI()\n".encode("latin-1"))
        bom = root / "app" / "bom.py"
        bom.write_bytes(b"\xef\xbb\xbffrom fastapi import FastAPI\napp = FastAPI()\n")
        code, out = run(root, True)
        now = {n: (root / n).read_text(encoding="utf-8") for n in files}
        check("migrate: a folder: changed files", [n for n in files if now[n] != files[n]], ["app/core.py"])
        check("migrate: a name that other files take", now["app/core.py"], "from salama import Salama as FastAPI\n")
        check("migrate: latin-1", latin.read_bytes(), "# -*- coding: latin-1 -*-\nfrom salama import Salama\nx = 'é'; app = Salama()\n".encode("latin-1"))
        check("migrate: byte order mark", bom.read_bytes(), b"\xef\xbb\xbffrom salama import Salama\napp = Salama()\n")
        places = ("app/bad.py:2", "requirements.txt:2", "pyproject.toml:2", "Dockerfile:2", "run.sh:1", "Dockerfile.dev:1")
        check("migrate: other files are noted", [code, [p for p in places if p not in out], "requirements.txt:3" in out, "env" in out], [0, [], False, False])
    check("migrate: no such folder", run("no-such-folder")[0], 2)
