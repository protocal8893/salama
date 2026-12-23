"""LLM gateway on salama.

    python app_salama.py [PORT]            # http://127.0.0.1:8700/docs
    GW_MODE=rust python app_salama.py      # relay tokens in Rust (salama.ProxyStream)
    WORKERS=4 python app_salama.py         # 4 processes (Python 3.14); on 3.14t one process uses all cores
"""
import os
import sys

import salama
from salama import Salama

import gateway
import routes

app = Salama(title="LLM gateway (salama)", version="0.1.0")
app.include_router(routes.make_router(salama, rust_relay=gateway.MODE == "rust"))


@app.on_loop_shutdown
async def _close_client():
    await gateway.close_clients()


if __name__ == "__main__":
    app.run(os.environ.get("HOST", "127.0.0.1"), int(sys.argv[1]) if len(sys.argv) > 1 else 8700,
            workers=int(os.environ.get("WORKERS", "1")), threads=int(os.environ.get("THREADS", "0")),
            loops=int(os.environ.get("LOOPS", "0")))
