"""As `fastapi.concurrency`."""
import asyncio

__all__ = ["run_in_threadpool"]


async def run_in_threadpool(func, *args, **kwargs):
    """Run a blocking function in a thread and wait for its result without blocking the event loop."""
    return await asyncio.to_thread(func, *args, **kwargs)
