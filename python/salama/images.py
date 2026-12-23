"""Image optimisation helpers (see `Salama.images`).

The Rust core resizes, converts and caches; this module holds the safe remote fetcher and the
helpers that write <img> tags with srcset/sizes/width/height/lazy loading for you.
"""
from __future__ import annotations

import html
import http.client
import ipaddress
import socket
import ssl
import time
import urllib.parse

# Must match WIDTHS in src/images.rs.
WIDTHS = (32, 64, 128, 256, 384, 512, 768, 1024, 1536, 2048)


def transform(data: bytes, width: int | None = None, format: str = "auto",
              max_pixels: int = 40_000_000) -> tuple[bytes, str]:
    """Resize/convert image bytes in Rust (same code as the image mount): returns
    (bytes, content_type). format: "avif", "webp", "jpeg" or "auto". Never enlarges; applies
    EXIF rotation; raises ValueError for broken or oversized images."""
    from . import salama_core

    return salama_core.image_transform(data, width, format, max_pixels)


def stats() -> list[dict]:
    """Counters of this process's image mounts."""
    from . import salama_core

    keys = ("path", "memory_hits", "disk_hits", "transforms", "errors", "memory_entries", "memory_bytes")
    return [dict(zip(keys, row)) for row in salama_core.images_stats()]


# ---------------------------------------------------------------- remote fetch (SSRF-safe)
class _PinnedHTTPS(http.client.HTTPSConnection):
    """HTTPS to an address checked beforehand (a second DNS answer cannot point elsewhere)."""

    def __init__(self, host: str, ip: str, **kw):
        super().__init__(host, 443, **kw)
        self._ip = ip

    def connect(self) -> None:
        sock = socket.create_connection((self._ip, 443), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def make_fetcher(allowed_hosts, timeout: float = 10.0):
    """fetch(url, max_bytes) -> bytes, for the Rust image mount.

    Only https:// URLs of `allowed_hosts`, only public IP addresses, no redirects, at most
    `max_bytes`, `timeout` seconds in all. Raises LookupError for 404, OSError otherwise."""
    allowed = frozenset(h.lower() for h in allowed_hosts)
    ctx = ssl.create_default_context()

    def fetch(url: str, max_bytes: int) -> bytes:
        u = urllib.parse.urlsplit(url)
        host = (u.hostname or "").lower()
        if u.scheme != "https" or host not in allowed or u.port not in (None, 443) or u.username or u.password:
            raise PermissionError(f"host not allowed: {host}")
        deadline = time.monotonic() + timeout
        addrs = {a[4][0] for a in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
        if not addrs:
            raise OSError("no address")
        for a in addrs:
            ip = ipaddress.ip_address(a.split("%")[0])
            if not ip.is_global or ip.is_multicast:
                raise PermissionError(f"{host} resolves to a non-public address")
        conn = _PinnedHTTPS(host, sorted(addrs)[0], timeout=timeout, context=ctx)
        try:
            path = urllib.parse.quote(u.path or "/", safe="/-_.~%!$&'()*+,;=:@")
            conn.request("GET", path + (f"?{u.query}" if u.query else ""),
                         headers={"User-Agent": "salama-images/1", "Accept": "image/*"})
            r = conn.getresponse()
            if r.status == 404:
                raise LookupError("not found at the source")
            if r.status != 200:  # redirects included: never followed
                raise OSError(f"source answered HTTP {r.status}")
            ctype = (r.getheader("content-type") or "").lower()
            if not ctype.startswith("image/"):
                raise OSError(f"source sent {ctype or 'no content type'}, not an image")
            length = r.getheader("content-length")
            if length and length.isdigit() and int(length) > max_bytes:
                raise OSError("image too large")
            chunks, size = [], 0
            while True:
                if time.monotonic() > deadline:
                    raise TimeoutError("image source too slow")
                b = r.read(65536)
                if not b:
                    break
                size += len(b)
                if size > max_bytes:
                    raise OSError("image too large")
                chunks.append(b)
            return b"".join(chunks)
        finally:
            conn.close()

    return fetch


# ---------------------------------------------------------------- <img> helpers
def image_url(src: str, width: int | None = None, prefix: str = "/img", version: str | None = None) -> str:
    """URL of `src` through the image mount. `src` is a path under the mount's directory
    ("posters/a.jpg") or a full https URL of an allowed host."""
    if src.startswith("https://"):
        u = urllib.parse.urlsplit(src)
        path = u.netloc + u.path
    else:
        path = src.lstrip("/")
    q = []
    if width:
        q.append(f"w={int(width)}")
    if version:
        q.append(f"v={urllib.parse.quote(str(version))}")
    return f"{prefix.rstrip('/')}/{urllib.parse.quote(path, safe='/-_.~')}" + (("?" + "&".join(q)) if q else "")


def candidate_widths(display_width: int | None) -> list[int]:
    """Widths worth offering for an image shown `display_width` CSS pixels wide (1x to 2x screens)."""
    if not display_width:
        return [w for w in WIDTHS if 256 <= w <= 2048]
    lo, hi = display_width, display_width * 2
    ws = [w for w in WIDTHS if w >= 64 and lo * 0.75 <= w]
    out = []
    for w in ws:
        out.append(w)
        if w >= hi:
            break
    return out or [WIDTHS[-1]]


def img_tag(src: str, alt: str = "", *, width: int | None = None, height: int | None = None,
            sizes: str | None = None, priority: bool = False, prefix: str = "/img",
            version: str | None = None, attrs: dict | None = None) -> str:
    """An <img> that loads the right size and format by itself.

    width/height: the size it is shown at (CSS pixels); they also reserve its space, so the page
    does not jump when it arrives. priority=True for the main image at the top of the page
    (loads first, not lazily)."""
    ws = candidate_widths(width)
    a = {
        "src": image_url(src, ws[0] if width else None, prefix, version),
        "srcset": ", ".join(f"{image_url(src, w, prefix, version)} {w}w" for w in ws),
        "sizes": sizes or (f"{width}px" if width else "100vw"),
        "alt": alt,
        "decoding": "async",
    }
    if width:
        a["width"] = str(width)
    if height:
        a["height"] = str(height)
    if priority:
        a["fetchpriority"] = "high"
    else:
        a["loading"] = "lazy"
    a.update(attrs or {})
    return "<img " + " ".join(f'{k}="{html.escape(str(v), quote=True)}"' for k, v in a.items()) + ">"


# The same helpers for plain-JavaScript pages: served at /_salama/img.js by Salama.images().
JS_HELPER = r"""// salama image helper: salamaImg(src, {alt, width, height, sizes, priority, cls, prefix})
(function (g) {
  var WIDTHS = [32, 64, 128, 256, 384, 512, 768, 1024, 1536, 2048];
  var PREFIX = "%PREFIX%";
  function esc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
    return {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]; }); }
  function url(src, w, prefix) {
    var p = String(src || "");
    if (p.indexOf("https://") === 0) p = p.slice(8); else p = p.replace(/^\/+/, "");
    p = p.split("?")[0].split("/").map(encodeURIComponent).join("/");
    return (prefix || PREFIX) + "/" + p + (w ? "?w=" + w : "");
  }
  function widths(display) {
    if (!display) return WIDTHS.filter(function (w) { return w >= 256; });
    var out = [];
    for (var i = 0; i < WIDTHS.length; i++) {
      var w = WIDTHS[i];
      if (w < 64 || w < display * 0.75) continue;
      out.push(w);
      if (w >= display * 2) break;
    }
    return out.length ? out : [WIDTHS[WIDTHS.length - 1]];
  }
  function salamaImg(src, o) {
    o = o || {};
    if (!src) return "";
    var ws = widths(o.width), pre = o.prefix;
    var a = ['src="' + esc(url(src, o.width ? ws[0] : 0, pre)) + '"',
             'srcset="' + esc(ws.map(function (w) { return url(src, w, pre) + " " + w + "w"; }).join(", ")) + '"',
             'sizes="' + esc(o.sizes || (o.width ? o.width + "px" : "100vw")) + '"',
             'alt="' + esc(o.alt) + '"', 'decoding="async"'];
    if (o.width) a.push('width="' + o.width + '"');
    if (o.height) a.push('height="' + o.height + '"');
    a.push(o.priority ? 'fetchpriority="high"' : 'loading="lazy"');
    if (o.cls) a.push('class="' + esc(o.cls) + '"');
    if (o.blur) a.push('style="background:center/cover url(&quot;' + esc(url(src, 32, pre)) + '&quot;)"');
    return "<img " + a.join(" ") + ">";
  }
  g.salamaImg = salamaImg;
  g.salamaImgUrl = url;
})(typeof window !== "undefined" ? window : globalThis);
"""
