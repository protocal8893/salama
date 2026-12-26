class TrustedHostMiddleware:
    """For `app.add_middleware(TrustedHostMiddleware, allowed_hosts=["example.com", "*.example.com"])`: requests
    for another host get 400. Checked in Rust before anything else, so also for static files, cached answers
    and WebSockets."""
    __salama_middleware__ = "hosts"
