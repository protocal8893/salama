"""IoT dashboard on salama.

    python app_salama.py [PORT]        # http://127.0.0.1:8750/  (dashboard), /docs
    WORKERS=4 python app_salama.py     # 4 processes (Python 3.14): summaries and alerts reach every
                                     # viewer through the master process; on 3.14t one process
                                     # uses all cores
    IOT_DB=postgresql://... python app_salama.py   # also store every reading (executemany)
"""
import os
import sys

import salama
from salama import Salama

import routes

router, lifespan = routes.make(salama)
app = Salama(title="IoT dashboard (salama)", version="0.1.0", lifespan=lifespan,
           max_connections=int(os.environ.get("MAX_CONNECTIONS", "30000")))
app.include_router(router)

if __name__ == "__main__":
    app.run(os.environ.get("HOST", "127.0.0.1"), int(sys.argv[1]) if len(sys.argv) > 1 else 8750,
            workers=int(os.environ.get("WORKERS", "1")), threads=int(os.environ.get("THREADS", "0")),
            loops=int(os.environ.get("LOOPS", "0")))
