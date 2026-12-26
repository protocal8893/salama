class HTTPSRedirectMiddleware:
    """For `app.add_middleware(HTTPSRedirectMiddleware)`: http is sent on to https (307), in Rust, for every path.
    salama itself speaks http: a proxy does the https and says so in `X-Forwarded-Proto`, which counts only
    from `Salama(trusted_proxies=...)`."""
    __salama_middleware__ = "https"
