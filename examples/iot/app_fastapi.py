"""The same IoT dashboard on FastAPI (same routes.py and iot.py; broadcast with asyncio queues).

    uvicorn app_fastapi:app --port 8751
(One process: with --workers each worker would only reach its own viewers.)
"""
import fastapi
from fastapi import FastAPI

import routes

router, lifespan = routes.make(fastapi)
app = FastAPI(title="IoT dashboard (FastAPI)", version="0.1.0", lifespan=lifespan)
app.include_router(router)
