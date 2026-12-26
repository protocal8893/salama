"""As `starlette.middleware.sessions`: `request.session`, a dict kept in a signed cookie.

    app.add_middleware(SessionMiddleware, secret_key=os.environ["SECRET_KEY"])

    @app.post("/login")
    def login(request: Request):
        request.session["user"] = "ann"

The browser can read the cookie but not change it. It holds JSON and must stay under 4 KB.
"""
from __future__ import annotations

import binascii
import copy
import hashlib
import hmac
import json
import time
import warnings
from base64 import b64decode, b64encode, urlsafe_b64decode, urlsafe_b64encode
from typing import Any

from ..datastructures import Headers

__all__ = ["Session", "SessionMiddleware"]


class Session(dict):
    accessed = False
    modified = False

    def _changed(self) -> None:
        self.accessed = self.modified = True

    def mark_accessed(self) -> None:
        self.accessed = True

    def mark_modified(self) -> None:
        """Call this after a change inside a value: `session["cart"].append(3)` is not noticed by itself."""
        self._changed()

    def __setitem__(self, key: str, value: Any) -> None:
        self._changed()
        super().__setitem__(key, value)

    def __delitem__(self, key: str) -> None:
        self._changed()
        super().__delitem__(key)

    def clear(self) -> None:
        self._changed()
        super().clear()

    def pop(self, key: str, *default: Any) -> Any:
        if key in self:
            self._changed()
        return super().pop(key, *default)

    def popitem(self) -> tuple:
        item = super().popitem()
        self._changed()
        return item

    def setdefault(self, key: str, default: Any = None) -> Any:
        if key not in self:
            self._changed()
        return super().setdefault(key, default)

    def update(self, *args: Any, **kwargs: Any) -> None:
        self._changed()
        super().update(*args, **kwargs)

    def __ior__(self, other: Any) -> "Session":
        self._changed()
        super().update(other)
        return self


def _b64(data: bytes) -> bytes:
    return urlsafe_b64encode(data).rstrip(b"=")


class SessionMiddleware:
    __salama_middleware__ = "session"

    def __init__(self, app: Any, secret_key: Any, session_cookie: str = "session", max_age: int | None = 14 * 24 * 60 * 60,
                 path: str = "/", same_site: str = "lax", https_only: bool = False, domain: str | None = None,
                 partitioned: bool = False):
        self.app = app
        if not str(secret_key):
            raise ValueError("SessionMiddleware: secret_key is empty, so anyone could write a session")
        if same_site not in ("lax", "strict", "none"):
            raise ValueError("SessionMiddleware: same_site must be 'lax', 'strict' or 'none'")
        # signed as itsdangerous.TimestampSigner does, so sessions survive a move from Starlette
        self._key = hashlib.sha1(b"itsdangerous.Signer" + b"signer" + str(secret_key).encode()).digest()
        self.session_cookie, self.max_age, self.path = session_cookie, max_age, path
        self.security_flags = ("httponly; samesite=" + same_site + ("; secure" if https_only else "")
                               + (f"; domain={domain}" if domain is not None else "") + ("; partitioned" if partitioned else ""))

    def _signature(self, value: bytes) -> bytes:
        return _b64(hmac.new(self._key, value, hashlib.sha1).digest())

    def sign(self, data: bytes) -> bytes:
        now = int(time.time())
        value = data + b"." + _b64(now.to_bytes((now.bit_length() + 7) // 8, "big"))
        return value + b"." + self._signature(value)

    def unsign(self, signed: bytes) -> bytes | None:
        """The data, or None when it was changed, is signed with another key, or is too old."""
        value, _, signature = signed.rpartition(b".")
        if not value or not hmac.compare_digest(signature, self._signature(value)):
            return None
        data, _, stamp = value.rpartition(b".")
        age = int(time.time()) - int.from_bytes(urlsafe_b64decode(stamp + b"=" * (-len(stamp) % 4)), "big")
        if self.max_age is not None and not 0 <= age <= self.max_age:
            return None
        return data

    def load(self, request: Any) -> Session:
        session = Session()
        if (cookie := request.cookies.get(self.session_cookie)) is not None:
            try:
                data = self.unsign(cookie.encode())
                if data is not None:
                    dict.update(session, json.loads(b64decode(data)))
                    session._stored = True
            except (binascii.Error, ValueError, TypeError):
                pass  # not a cookie of ours
        return session

    def save(self, session: Session, response: Any) -> Any:
        """`response` with what the session needs, or a changed copy: the app may send one object to many people."""
        if not session.accessed:
            return response
        response = copy.copy(response)
        response.headers = Headers(response.headers)
        vary = response.headers.get("vary", "")
        if not {"*", "cookie"} & {v.strip().lower() for v in vary.split(",")}:
            response.headers.append("vary", "Cookie")
        if session.modified and (session or getattr(session, "_stored", False)):
            if session:
                data = self.sign(b64encode(json.dumps(session).encode())).decode()
                if len(data) > 4000:
                    warnings.warn(f"the session is {len(data)} bytes as a cookie; browsers drop cookies over 4096, so keep "
                                  f"large data in a database and only its id in the session", stacklevel=2)
                lifetime = f"Max-Age={self.max_age}; " if self.max_age is not None else ""
            else:  # it was cleared
                data, lifetime = "null", "expires=Thu, 01 Jan 1970 00:00:00 GMT; "
            response._cookies = [*response._cookies, f"{self.session_cookie}={data}; path={self.path}; {lifetime}{self.security_flags}"]
        return response
