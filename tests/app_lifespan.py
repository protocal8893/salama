"""Lifespan / shutdown hooks test app: writes events to the file given as argv[2].

python tests/app_lifespan.py PORT LOGFILE [WORKERS]
"""
import contextlib
import os
import sys
import threading

from salama import Salama

LOG = sys.argv[2]


_lock = threading.Lock()


def log(msg: str) -> None:
    # one file per process (LOG.<pid>) and a lock per process: appends to one shared file from
    # several processes can overwrite each other on Windows
    with _lock, open(f"{LOG}.{os.getpid()}", "a") as f:
        f.write(f"{os.getpid()} {msg}\n")


@contextlib.asynccontextmanager
async def lifespan(app):
    log("lifespan-start")
    yield
    log("lifespan-end")


app = Salama(lifespan=lifespan)


@app.on_loop_shutdown
async def close_pool() -> None:
    log("loop-shutdown")


@app.on_shutdown
def bye() -> None:
    log("shutdown")


@app.get("/ping")
async def ping() -> dict:
    return {"ok": True}


if __name__ == "__main__":
    app.run("127.0.0.1", int(sys.argv[1]), workers=int(sys.argv[3]) if len(sys.argv) > 3 else 1, loops=2)
