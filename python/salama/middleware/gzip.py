class GZipMiddleware:
    """For `app.add_middleware(GZipMiddleware, minimum_size=1000)`; the same as `app.add_gzip(...)`."""
    __salama_middleware__ = "gzip"
