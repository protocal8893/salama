"""Fetch ~250 popular anime from the Jikan v4 API into anime.json.

Internal testing data only (MyAnimeList via Jikan): see NOTICE.md.
Raw pages are cached in .cache/ so re-runs do not hit the API again.

Usage: python fetch_jikan.py [--pages 10] [--refresh]
"""
import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CACHE = HERE / ".cache"
OUT = HERE / "anime.json"
URL = "https://api.jikan.moe/v4/top/anime?filter=bypopularity&page={page}"
USER_AGENT = "anime-demo-seed/0.1"
MIN_INTERVAL = 0.6  # seconds between requests (< 2 req/s)
MAX_TRIES = 6

_last_request = 0.0


def http_get_json(url):
    """GET url with rate limiting and exponential backoff. Raises on final failure."""
    global _last_request
    delay = 1.0
    last_err = None
    for attempt in range(1, MAX_TRIES + 1):
        wait = MIN_INTERVAL - (time.monotonic() - _last_request)
        if wait > 0:
            time.sleep(wait)
        _last_request = time.monotonic()
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last_err = f"HTTP {e.code}"
            if e.code != 429 and e.code < 500:
                raise RuntimeError(f"{url}: {last_err}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_err = f"{type(e).__name__}: {getattr(e, 'reason', e)}"
        print(f"  attempt {attempt}/{MAX_TRIES} failed ({last_err}); retry in {delay:.0f}s", file=sys.stderr)
        if attempt < MAX_TRIES:
            time.sleep(delay)
            delay *= 2
    raise RuntimeError(f"{url}: gave up after {MAX_TRIES} tries ({last_err})")


def fetch_page(page, refresh=False):
    path = CACHE / f"top_bypopularity_p{page:02d}.json"
    if path.exists() and not refresh:
        return json.loads(path.read_text(encoding="utf-8"))
    print(f"fetching page {page}")
    data = http_get_json(URL.format(page=page))
    CACHE.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return data


YT_ID = re.compile(r"(?:embed/|watch\?v=|youtu\.be/|[?&]v=)([A-Za-z0-9_-]{11})")


def youtube_id(trailer):
    if not trailer:
        return None
    if trailer.get("youtube_id"):
        return trailer["youtube_id"]
    for key in ("embed_url", "url"):
        m = YT_ID.search(trailer.get(key) or "")
        if m:
            return m.group(1)
    return None


def names(items):
    return [i["name"] for i in (items or []) if i.get("name")]


def convert(a):
    images = a.get("images") or {}
    poster = (images.get("webp") or {}).get("large_image_url") or (images.get("jpg") or {}).get("large_image_url")
    aired_from = ((a.get("aired") or {}).get("from") or None)
    if aired_from:
        aired_from = aired_from[:10]
    return {
        "mal_id": a["mal_id"],
        "title": a.get("title"),
        "title_english": a.get("title_english"),
        "title_japanese": a.get("title_japanese"),
        "synopsis": a.get("synopsis"),
        "type": a.get("type"),
        "status": a.get("status"),
        "season": a.get("season"),
        "year": a.get("year"),
        "studios": names(a.get("studios")),
        "genres": names(a.get("genres")),
        "themes": names(a.get("themes")),
        "demographics": names(a.get("demographics")),
        "score": a.get("score"),
        "scored_by": a.get("scored_by"),
        "rank": a.get("rank"),
        "popularity": a.get("popularity"),
        "members": a.get("members"),
        "episodes": a.get("episodes"),
        "duration": a.get("duration"),
        "rating": a.get("rating"),
        "airing_day": (a.get("broadcast") or {}).get("day"),
        "aired_from": aired_from,
        "poster_url": poster,
        "trailer_youtube_id": youtube_id(a.get("trailer")),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", type=int, default=10, help="pages of 25 (default 10 = 250 anime)")
    ap.add_argument("--refresh", action="store_true", help="ignore cached pages")
    args = ap.parse_args()

    t0 = time.monotonic()
    seen = {}
    for page in range(1, args.pages + 1):
        try:
            data = fetch_page(page, args.refresh)
        except RuntimeError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            print("Jikan fetch failed; anime.json not written.", file=sys.stderr)
            return 1
        for a in data.get("data", []):
            if a.get("mal_id") not in seen:
                seen[a["mal_id"]] = convert(a)
        if not (data.get("pagination") or {}).get("has_next_page", True):
            break

    # Keep trailer_ok from a previous check_trailers.py run if present.
    if OUT.exists():
        try:
            old = {a["mal_id"]: a for a in json.loads(OUT.read_text(encoding="utf-8"))}
            for mid, a in seen.items():
                o = old.get(mid)
                if o and "trailer_ok" in o and o.get("trailer_youtube_id") == a["trailer_youtube_id"]:
                    a["trailer_ok"] = o["trailer_ok"]
        except (ValueError, KeyError):
            pass

    anime = sorted(seen.values(), key=lambda a: (a["popularity"] or 10**9, a["mal_id"]))
    OUT.write_text(json.dumps(anime, ensure_ascii=False, indent=1), encoding="utf-8")
    with_trailer = sum(1 for a in anime if a["trailer_youtube_id"])
    print(f"wrote {OUT.name}: {len(anime)} anime, {with_trailer} with a trailer id ({time.monotonic() - t0:.1f}s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
