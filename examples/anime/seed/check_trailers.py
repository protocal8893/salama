"""Check trailer YouTube ids with YouTube oEmbed and verify Blender fallback videos.

- Sets `trailer_ok` (true/false) on every entry of anime.json (id is kept either way).
- Verifies the Blender Studio open-movie candidates below and writes fallback_videos.json
  with only those whose oEmbed author is an official Blender channel and whose title matches.
Results are cached in .cache/oembed.json.

Usage: python check_trailers.py [--refresh]
"""
import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CACHE_FILE = HERE / ".cache" / "oembed.json"
ANIME = HERE / "anime.json"
FALLBACK = HERE / "fallback_videos.json"
USER_AGENT = "anime-demo-seed/0.1"
MIN_INTERVAL = 0.2  # <= 5 req/s
MAX_TRIES = 5

# Candidate official uploads of Blender open movies (CC-BY). Each is verified below;
# `match` = words that must appear in the oEmbed title.
CANDIDATES = [
    {"youtube_id": "_cMxraX_5RE", "title": "Sprite Fright", "match": ["sprite fright"]},
    {"youtube_id": "WhWc3b3KhnY", "title": "Spring", "match": ["spring"]},
    {"youtube_id": "UXqq0ZvbOnk", "title": "Charge", "match": ["charge"]},
    {"youtube_id": "PVGeM40dABA", "title": "Coffee Run", "match": ["coffee run"]},
    {"youtube_id": "mN0zPOpADL4", "title": "Agent 327: Operation Barbershop", "match": ["agent 327"]},
    {"youtube_id": "Y-rmzh0PI3c", "title": "Cosmos Laundromat", "match": ["cosmos laundromat"]},
    {"youtube_id": "pKmSdY56VtY", "title": "Hero", "match": ["hero"]},
    {"youtube_id": "aqz-KE-bpKQ", "title": "Big Buck Bunny", "match": ["big buck bunny"]},
    {"youtube_id": "eRsGyueVLvQ", "title": "Sintel", "match": ["sintel"]},
    {"youtube_id": "R6MlUcmOul8", "title": "Tears of Steel", "match": ["tears of steel"]},
]
OFFICIAL_AUTHORS = {"blender", "blender studio", "blender foundation", "blender animation studio"}

_last = 0.0


def oembed(video_id):
    """Return {"status": int, "title":..., "author_name":...}; status 0 = network failure."""
    global _last
    url = "https://www.youtube.com/oembed?" + urllib.parse.urlencode(
        {"url": f"https://www.youtube.com/watch?v={video_id}", "format": "json"})
    delay = 1.0
    for attempt in range(1, MAX_TRIES + 1):
        wait = MIN_INTERVAL - (time.monotonic() - _last)
        if wait > 0:
            time.sleep(wait)
        _last = time.monotonic()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=20) as resp:
                d = json.loads(resp.read().decode("utf-8"))
                return {"status": 200, "title": d.get("title"), "author_name": d.get("author_name")}
        except urllib.error.HTTPError as e:
            if e.code in (400, 401, 403, 404):
                return {"status": e.code}
            err = f"HTTP {e.code}"
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            err = f"{type(e).__name__}"
        print(f"  {video_id}: attempt {attempt} failed ({err}); retry in {delay:.0f}s", file=sys.stderr)
        if attempt < MAX_TRIES:
            time.sleep(delay)
            delay *= 2
    return {"status": 0}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true", help="ignore cached oEmbed results")
    args = ap.parse_args()
    t0 = time.monotonic()

    cache = {}
    if CACHE_FILE.exists() and not args.refresh:
        cache = json.loads(CACHE_FILE.read_text(encoding="utf-8"))

    def check(vid):
        if vid not in cache or cache[vid].get("status") == 0:
            cache[vid] = oembed(vid)
        return cache[vid]

    try:
        # Fallback videos
        fallback = []
        for c in CANDIDATES:
            r = check(c["youtube_id"])
            title = (r.get("title") or "").lower()
            ok = (r["status"] == 200
                  and (r.get("author_name") or "").lower() in OFFICIAL_AUTHORS
                  and all(m in title for m in c["match"]))
            print(f"fallback {c['youtube_id']} {c['title']!r}: "
                  f"{'VERIFIED' if ok else 'rejected'} ({r['status']}, {r.get('author_name')!r}, {r.get('title')!r})")
            if ok:
                fallback.append({"youtube_id": c["youtube_id"], "title": r["title"],
                                 "author_name": r["author_name"], "license": "CC-BY",
                                 "source": "Blender Studio"})
        FALLBACK.write_text(json.dumps(fallback, ensure_ascii=False, indent=1), encoding="utf-8")

        # Anime trailers
        if not ANIME.exists():
            print("anime.json not found: run fetch_jikan.py first", file=sys.stderr)
            return 1
        anime = json.loads(ANIME.read_text(encoding="utf-8"))
        passed = failed = missing = unknown = 0
        for a in anime:
            vid = a.get("trailer_youtube_id")
            if not vid:
                a["trailer_ok"] = False
                missing += 1
                continue
            r = check(vid)
            a["trailer_ok"] = r["status"] == 200
            if r["status"] == 200:
                passed += 1
            elif r["status"] == 0:
                unknown += 1
            else:
                failed += 1
        ANIME.write_text(json.dumps(anime, ensure_ascii=False, indent=1), encoding="utf-8")
    finally:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")

    print(json.dumps({
        "anime": len(anime),
        "trailers_ok": passed,
        "trailers_unavailable": failed,
        "trailers_network_error": unknown,
        "no_trailer_id": missing,
        "fallback_videos_verified": len(fallback),
        "seconds": round(time.monotonic() - t0, 1),
    }, indent=1))
    if len(fallback) < 3:
        print("WARNING: fewer than 3 fallback videos verified", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
