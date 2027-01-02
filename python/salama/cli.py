"""Command line: `salama run main:app`, `salama new myapi`, `salama migrate .`, `salama --version`.

Also available as `python -m salama ...`.
"""
from __future__ import annotations

import argparse
import importlib
import io
import os
import subprocess
import sys
import time
from pathlib import Path

_STARTER = '''"""My API, built with Salama. Run it:  salama run main:app  then open http://127.0.0.1:8000/docs"""
from pydantic import BaseModel

from salama import Salama

app = Salama(title="{name}")


class Item(BaseModel):
    name: str
    price: float
    quantity: int = 1


@app.get("/")
def hello() -> dict:
    return {{"message": "Hello from {name}!"}}


@app.get("/items/{{item_id}}")
def get_item(item_id: int, verbose: bool = False) -> dict:
    return {{"id": item_id, "verbose": verbose}}


@app.post("/items")
def create_item(item: Item) -> dict:
    return {{"name": item.name, "total": item.price * item.quantity}}


if __name__ == "__main__":
    app.run("127.0.0.1", 8000)
'''


def _fail(msg: str) -> None:
    print(f"salama: error: {msg}", file=sys.stderr)
    sys.exit(2)


def _print_app_error(e: BaseException) -> None:
    """The traceback without the import machinery and salama's own frames above the app's code."""
    import traceback

    here = str(Path(__file__).parent)
    tb = e.__traceback__
    while tb is not None and (tb.tb_frame.f_code.co_filename.startswith((here, "<frozen"))
                              or tb.tb_frame.f_code.co_filename == importlib.__file__):
        tb = tb.tb_next
    traceback.print_exception(type(e), e, tb)


def _split_target(target: str) -> tuple[str, str, Path]:
    """`module:attr` or `path/to/file.py:attr` -> (module name, attr, folder to import from)."""
    head, sep, tail = target.rpartition(":")
    if sep and tail and not tail.startswith(("\\", "/")):  # not the ':' of a Windows drive
        mod_name, attr = head, tail
    else:
        mod_name, attr = target, "app"
    if mod_name.endswith(".py") or "/" in mod_name or "\\" in mod_name:
        path = Path(mod_name).resolve()
        if not path.is_file():
            _fail(f"file not found: {mod_name}")
        return path.stem, attr, path.parent
    return mod_name, attr, Path.cwd()


def load_app(target: str):
    """Import the app by import string, so worker processes can import it the same way."""
    from . import Salama, SalamaError

    mod_name, attr, folder = _split_target(target)
    sys.path.insert(0, str(folder))
    try:
        module = importlib.import_module(mod_name)
    except ModuleNotFoundError as e:
        if e.name in ("pydantic", "fastapi"):
            _fail(f"{mod_name}.py imports {e.name}, which is not installed in this Python; "
                  + ("pip install pydantic" if e.name == "pydantic" else
                     "to run a FastAPI app on salama change its imports: `from fastapi` -> `from salama`, "
                     "FastAPI() -> Salama() (docs/migrate-from-fastapi.md)"))
        if e.name == mod_name:
            _fail(f"cannot find module '{mod_name}' in {folder}; run salama from the folder that "
                  f"contains {mod_name}.py, or pass the file path (salama run path/to/{mod_name}.py:{attr})")
        _print_app_error(e)
        sys.exit(1)
    except SalamaError as e:
        _fail(str(e))
    except Exception as e:  # noqa: BLE001  a mistake in the app: show only its own lines
        _print_app_error(e)
        sys.exit(1)
    app = getattr(module, attr, None)
    if app is None:
        found = [k for k, v in vars(module).items() if isinstance(v, Salama)]
        hint = f"; did you mean '{mod_name}:{found[0]}'?" if found else "; create it with `app = Salama()`"
        _fail(f"module '{mod_name}' has no attribute '{attr}'{hint}")
    if not isinstance(app, Salama):
        _fail(f"'{mod_name}:{attr}' is a {type(app).__name__}, not a Salama app")
    return app


def _cpu_count() -> int:
    return (getattr(os, "process_cpu_count", None) or os.cpu_count)() or 1


def _choose_workers(requested: int | None) -> int:
    if requested is not None:
        return max(1, requested)
    if getattr(sys, "_is_gil_enabled", lambda: True)():
        n = _cpu_count()
        print(f"salama: Python with the GIL -> {n} worker processes, one per CPU (set --workers to change)\n"
              f"salama: each process has its own memory: keep shared data in a database, or use --workers 1")
        return n
    print("salama: free-threaded Python -> 1 process with many threads (set --workers to change)")
    return 1


def _snapshot(folder: Path) -> dict[Path, float]:
    out = {}
    for p in folder.rglob("*.py"):
        # only folders inside the project count: the project itself may be under a dot-folder
        if any(part.startswith(".") or part in ("__pycache__", "node_modules", "target")
               for part in p.relative_to(folder).parts):
            continue
        try:
            out[p] = p.stat().st_mtime
        except OSError:
            pass
    return out


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()  # worker processes watch their parent and exit with it
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _reload_loop(args: argparse.Namespace) -> None:
    """Run the server in a child process; restart it when a .py file changes (polling, no extra packages)."""
    _, _, folder = _split_target(args.app)
    cmd = [sys.executable, "-m", "salama", "run", args.app, "--host", args.host, "--port", str(args.port),
           "--workers", "1", "--threads", str(args.threads)]
    print(f"salama: --reload: watching {folder} for .py changes (runs 1 process)")
    seen = _snapshot(folder)
    # The child exits when this process goes away (its stdin pipe closes), even if killed.
    env = dict(os.environ, SALAMA_SUPERVISED="1")

    def spawn() -> subprocess.Popen:
        return subprocess.Popen(cmd, stdin=subprocess.PIPE, env=env)

    proc = spawn()
    reported = False
    try:
        while True:
            time.sleep(0.5)
            if proc.poll() is not None and not reported:
                reported = True
                print("salama: the app stopped (see above); fix it and save, and it starts again", flush=True)
            now = _snapshot(folder)
            if now != seen:
                changed = sorted({p.name for p in set(now) ^ set(seen)}
                                 | {p.name for p in now if p in seen and now[p] != seen[p]})
                print(f"salama: {', '.join(changed)} changed, restarting")
                seen = now
                _stop(proc)
                proc = spawn()
                reported = False
    except KeyboardInterrupt:
        pass
    finally:
        _stop(proc)


def _quote(name: str) -> str:
    return f'"{name}"' if " " in name else name


def _new(name: str) -> None:
    folder = Path(name)
    if folder.exists() and any(folder.iterdir()):
        _fail(f"folder '{name}' already exists and is not empty; pick another name")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "main.py").write_text(_STARTER.format(name=folder.name), encoding="utf-8")
    print(f"Created {folder / 'main.py'}\n\nNext:\n  cd {_quote(name)}\n  salama run main:app --reload\n"
          f"  then open http://127.0.0.1:8000/docs")


def main(argv: list[str] | None = None) -> None:
    from . import SalamaError, __version__

    ap = argparse.ArgumentParser(prog="salama", description="Salama: FastAPI-style Python APIs with a Rust core.")
    ap.add_argument("--version", action="version", version=f"salama {__version__} (Python {sys.version.split()[0]})")
    sub = ap.add_subparsers(dest="cmd")

    run = sub.add_parser("run", help="serve an app, e.g. `salama run main:app`")
    run.add_argument("app", help="module:attribute or file.py:attribute, e.g. main:app (attribute defaults to 'app')")
    run.add_argument("--host", default="127.0.0.1", help="0.0.0.0 accepts other machines (default 127.0.0.1)")
    run.add_argument("--port", type=int, default=8000)
    run.add_argument("--workers", type=int, default=None,
                     help="processes (default: CPU count on Python with the GIL, 1 on free-threaded Python)")
    run.add_argument("--threads", type=int, default=0, help="Rust threads per process (0 = auto)")
    run.add_argument("--reload", action="store_true", help="restart when a .py file changes (for development)")

    new = sub.add_parser("new", help="create a starter project, e.g. `salama new myapi`")
    new.add_argument("name")

    move = sub.add_parser("migrate", help="move a FastAPI project to salama, e.g. `salama migrate .` (shows the changes first)")
    move.add_argument("path", help="a folder or a .py file")
    move.add_argument("--write", action="store_true", help="change the files (without it they are only read)")

    args = ap.parse_args(argv)
    if args.cmd is None:
        ap.print_help()
        return
    if args.cmd == "new":
        _new(args.name)
        return
    if args.cmd == "migrate":
        from .migrate import migrate
        for stream in (sys.stdout, sys.stderr):  # a console or a pipe that cannot show every letter of the project
            if isinstance(stream, io.TextIOWrapper):
                stream.reconfigure(errors="replace")
        if code := migrate(args.path, args.write):
            sys.exit(code)
        return
    if args.reload:
        _reload_loop(args)
        return
    if os.environ.pop("SALAMA_SUPERVISED", None):
        def exit_with_supervisor() -> None:
            # returns at EOF: the --reload supervisor stopped or died. (os.read, not sys.stdin: a
            # thread waiting inside sys.stdin makes Python abort when the app fails to start)
            while os.read(0, 1024):
                pass
            os._exit(0)

        import threading

        threading.Thread(target=exit_with_supervisor, daemon=True).start()
    app = load_app(args.app)
    workers = _choose_workers(args.workers)
    try:
        app.run(args.host, args.port, threads=args.threads, workers=workers)
    except SalamaError as e:
        _fail(str(e))


if __name__ == "__main__":
    main()
