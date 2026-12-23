"""Slow startup test app: the lifespan takes 3 s (1 s in the first of several workers), then
writes DIR/started.<pid>. With "fail" as DIR the startup hook raises instead.

python tests/app_slow_start.py PORT DIR|fail [WORKERS]
"""
import contextlib
import os
import sys
import time
from pathlib import Path

from salama import Salama

WORKERS = int(sys.argv[3]) if len(sys.argv) > 3 else 1


@contextlib.asynccontextmanager
async def lifespan(app):
    if sys.argv[2] == "fail":
        raise RuntimeError("startup went wrong")
    folder, delay = Path(sys.argv[2]), 3
    if WORKERS > 1:  # one worker is ready early: the port must wait for the other one too
        try:
            (folder / "first").touch(exist_ok=False)
            delay = 1
        except FileExistsError:
            pass
    time.sleep(delay)  # blocking, like loading a model
    (folder / f"started.{os.getpid()}").touch()
    yield


app = Salama(lifespan=lifespan)


@app.get("/ping")
async def ping() -> dict:
    return {"ok": True}


if __name__ == "__main__":
    app.run("127.0.0.1", int(sys.argv[1]), workers=WORKERS, loops=1)
