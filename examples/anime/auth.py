"""Passwords (PBKDF2-SHA256) and HS256 JWT tokens, standard library only."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time

if not os.environ.get("ANIME_SECRET"):
    # No fixed default: a secret everyone can read lets anyone sign tokens for any user.
    # A random one per run (put in the environment, so worker processes share it) means
    # logins do not survive a restart; set ANIME_SECRET to keep them.
    os.environ["ANIME_SECRET"] = secrets.token_hex(32)
SECRET = os.environ["ANIME_SECRET"].encode()
ITERATIONS = 100_000  # old PBKDF2 hashes (still accepted, replaced by scrypt at the next login)
# scrypt cost "n,r,p". Default 2**14,8,1: about 0.2 s and 16 MiB per hash on the test laptop
# (i7-10510U). OWASP's minimum (e.g. 131072,8,1 = 128 MiB) took 1.0-1.6 s there; set
# ANIME_SCRYPT=131072,8,1 for it. Each hash stores its own cost, so changing this is safe:
# older hashes keep working and are upgraded at the next successful login.
SCRYPT = tuple(int(x) for x in os.environ.get("ANIME_SCRYPT", "16384,8,1").split(","))
TOKEN_TTL = 7 * 24 * 3600


class LoginLimiter:
    """At most `attempts` failed logins per account in `window` seconds (per process), then 429.
    Keyed by account, not by address: the server does not see client addresses behind a proxy."""

    def __init__(self, attempts: int = 5, window: int = 900, max_keys: int = 100_000):
        self.attempts, self.window, self.max_keys = attempts, window, max_keys
        self.fails: dict[str, list[float]] = {}
        self.lock = threading.Lock()

    def blocked(self, username: str) -> int:
        """Seconds to wait, or 0."""
        now = time.time()
        with self.lock:
            recent = [t for t in self.fails.get(username.lower(), []) if now - t < self.window]
            if len(recent) < self.attempts:
                return 0
            return int(recent[0] + self.window - now) + 1

    def failed(self, username: str) -> None:
        now = time.time()
        with self.lock:
            if len(self.fails) >= self.max_keys:  # bound the memory: drop the stale entries
                self.fails = {k: v for k, v in self.fails.items() if now - v[-1] < self.window}
            key = username.lower()
            self.fails[key] = [t for t in self.fails.get(key, []) if now - t < self.window][-self.attempts:] + [now]

    def succeeded(self, username: str) -> None:
        with self.lock:
            self.fails.pop(username.lower(), None)


LOGIN_LIMIT = LoginLimiter(int(os.environ.get("ANIME_LOGIN_ATTEMPTS", "5")))


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=32,
                          maxmem=min(2 * 128 * r * (n + p) + (1 << 20), 2**31 - 1))


def hash_password(password: str, salt: bytes | None = None) -> str:
    """scrypt$n$r$p$salt$digest (slow on purpose: call it in a thread)."""
    salt = salt or secrets.token_bytes(16)
    n, r, p = SCRYPT
    return f"scrypt${n}${r}${p}${salt.hex()}${_scrypt(password, salt, n, r, p).hex()}"


def hash_password_pbkdf2(password: str, salt: bytes | None = None, iterations: int = ITERATIONS) -> str:
    """The old format (kept for tests and for databases made before scrypt)."""
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        kind, *parts = stored.split("$")
        if kind == "scrypt":
            n, r, p, salt, digest = parts
            got = _scrypt(password, bytes.fromhex(salt), int(n), int(r), int(p))
        elif kind == "pbkdf2_sha256":
            iterations, salt, digest = parts
            got = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iterations))
        else:
            return False
    except ValueError:
        return False
    return hmac.compare_digest(got.hex(), digest)


def needs_rehash(stored: str) -> bool:
    """True when the hash is not scrypt with the current cost (replace it after a good login)."""
    return not stored.startswith("scrypt$%d$%d$%d$" % SCRYPT)


# compared against when the username does not exist (same work as a real check)
DUMMY_HASH = hash_password(secrets.token_hex(8))


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


_HEADER = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())


def make_token(user_id: int, username: str, ttl: int = TOKEN_TTL) -> str:
    payload = _b64(json.dumps({"sub": str(user_id), "name": username, "exp": int(time.time()) + ttl},
                              separators=(",", ":")).encode())
    signing = f"{_HEADER}.{payload}".encode()
    return f"{_HEADER}.{payload}.{_b64(hmac.new(SECRET, signing, hashlib.sha256).digest())}"


def read_token(token: str) -> dict | None:
    """The token's claims, or None when it is malformed, forged or expired."""
    try:
        header, payload, sig = token.split(".")
        want = hmac.new(SECRET, f"{header}.{payload}".encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(_unb64(sig), want):
            return None
        claims = json.loads(_unb64(payload))
        if claims.get("exp", 0) < time.time():
            return None
        return {"id": int(claims["sub"]), "username": claims["name"]}
    except (ValueError, KeyError, TypeError):
        return None


def bearer(authorization: str | None) -> dict | None:
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    return read_token(authorization[7:].strip())
