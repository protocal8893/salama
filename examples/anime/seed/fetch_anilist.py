"""Fetch ~250 popular anime from the AniList GraphQL API into anime.json.

Writes the same schema as fetch_jikan.py (plus `anilist_id`, `duration_min`, `source`), so
check_trailers.py and generate.py work unchanged. Internal testing data only: see NOTICE.md.
Raw pages are cached in .cache/anilist-page-N.json so re-runs do not hit the API again.

Usage: python fetch_anilist.py [--pages 5] [--refresh]
"""
import argparse
import html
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
URL = "https://graphql.anilist.co"
USER_AGENT = "anime-demo-seed/0.1"
MIN_INTERVAL = 2.0  # seconds between requests
MAX_TRIES = 6
PER_PAGE = 50

QUERY = """
query ($page: Int, $perPage: Int) {
  Page(page: $page, perPage: $perPage) {
    pageInfo { currentPage hasNextPage }
    media(type: ANIME, sort: POPULARITY_DESC, isAdult: false) {
      id idMal
      title { romaji english native }
      description(asHtml: false)
      format status season seasonYear episodes duration
      genres
      tags { name category rank }
      averageScore popularity
      startDate { year month day }
      coverImage { extraLarge large }
      trailer { id site }
      studios(isMain: true) { nodes { name } }
    }
  }
}
"""

_last_request = 0.0


def post_graphql(variables):
    global _last_request
    body = json.dumps({"query": QUERY, "variables": variables}).encode("utf-8")
    delay = 2.0
    last_err = None
    for attempt in range(1, MAX_TRIES + 1):
        wait = MIN_INTERVAL - (time.monotonic() - _last_request)
        if wait > 0:
            time.sleep(wait)
        _last_request = time.monotonic()
        req = urllib.request.Request(URL, data=body, method="POST", headers={
            "User-Agent": USER_AGENT, "Content-Type": "application/json", "Accept": "application/json"})
        retry_after = None
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if data.get("errors"):
                raise RuntimeError(f"GraphQL errors: {data['errors']}")
            return data
        except urllib.error.HTTPError as e:
            last_err = f"HTTP {e.code}"
            if e.code != 429 and e.code < 500:
                raise RuntimeError(f"{URL}: {last_err}: {e.read()[:300]!r}") from e
            try:
                retry_after = float(e.headers.get("Retry-After") or 0) or None
            except ValueError:
                retry_after = None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_err = f"{type(e).__name__}: {getattr(e, 'reason', e)}"
        sleep_for = max(delay, retry_after or 0)
        print(f"  attempt {attempt}/{MAX_TRIES} failed ({last_err}); retry in {sleep_for:.0f}s", file=sys.stderr)
        if attempt < MAX_TRIES:
            time.sleep(sleep_for)
            delay *= 2
    raise RuntimeError(f"{URL}: gave up after {MAX_TRIES} tries ({last_err})")


def fetch_page(page, refresh=False):
    path = CACHE / f"anilist-page-{page}.json"
    if path.exists() and not refresh:
        return json.loads(path.read_text(encoding="utf-8"))
    print(f"fetching AniList page {page}")
    data = post_graphql({"page": page, "perPage": PER_PAGE})
    CACHE.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return data


def strip_html(text):
    if not text:
        return None
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    return re.sub(r"\n{3,}", "\n\n", text).strip() or None


def iso_date(d):
    if not d or not d.get("year"):
        return None
    return f"{d['year']:04d}-{(d.get('month') or 1):02d}-{(d.get('day') or 1):02d}"


YT_ID = re.compile(r"[A-Za-z0-9_-]{11}")


def youtube_id(trailer):
    """AniList trailer ids sometimes carry stray whitespace; keep only valid 11-char YouTube ids."""
    if (trailer.get("site") or "").lower() != "youtube":
        return None
    vid = (trailer.get("id") or "").strip()
    return vid if YT_ID.fullmatch(vid) else None


def convert(m, popularity_rank):
    trailer = m.get("trailer") or {}
    tags = sorted(m.get("tags") or [], key=lambda t: -(t.get("rank") or 0))
    score = m.get("averageScore")
    cover = m.get("coverImage") or {}
    dur = m.get("duration")
    return {
        "mal_id": m["idMal"] if m.get("idMal") else -m["id"],
        "anilist_id": m["id"],
        "title": (m.get("title") or {}).get("romaji"),
        "title_english": (m.get("title") or {}).get("english"),
        "title_japanese": (m.get("title") or {}).get("native"),
        "synopsis": strip_html(m.get("description")),
        "type": m.get("format"),
        "status": m.get("status"),
        "season": m.get("season"),
        "year": m.get("seasonYear"),
        "studios": [n["name"] for n in ((m.get("studios") or {}).get("nodes") or []) if n.get("name")],
        "genres": list(m.get("genres") or []),
        "themes": [t["name"] for t in tags if "Theme" in (t.get("category") or "")][:5],
        "demographics": [t["name"] for t in tags if (t.get("category") or "") == "Demographic"],
        "score": round(score / 10, 1) if score is not None else None,
        "scored_by": None,
        "rank": None,
        "popularity": popularity_rank,
        "members": m.get("popularity"),
        "episodes": m.get("episodes"),
        # Same string form as Jikan ("24 min per ep") so generate.py parses it unchanged.
        "duration": f"{dur} min per ep" if dur else None,
        "duration_min": dur,
        "rating": None,
        "airing_day": None,
        "aired_from": iso_date(m.get("startDate")),
        "poster_url": cover.get("extraLarge") or cover.get("large"),
        "trailer_youtube_id": youtube_id(trailer),
        "source": "anilist",
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", type=int, default=5, help="pages of 50 (default 5 = 250 anime)")
    ap.add_argument("--refresh", action="store_true", help="ignore cached pages")
    args = ap.parse_args()

    t0 = time.monotonic()
    media = []
    for page in range(1, args.pages + 1):
        try:
            data = fetch_page(page, args.refresh)
        except RuntimeError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            print("AniList fetch failed; anime.json not written.", file=sys.stderr)
            return 1
        p = data["data"]["Page"]
        media.extend(p["media"])
        if not p["pageInfo"].get("hasNextPage", True):
            break

    seen = {}
    for m in media:  # already in popularity order
        a = convert(m, len(seen) + 1)
        if a["mal_id"] not in seen:
            seen[a["mal_id"]] = a
        else:
            continue

    # Keep trailer_ok from a previous check_trailers.py run if the id is unchanged.
    if OUT.exists():
        try:
            old = {a["mal_id"]: a for a in json.loads(OUT.read_text(encoding="utf-8"))}
            for mid, a in seen.items():
                o = old.get(mid)
                if o and "trailer_ok" in o and o.get("trailer_youtube_id") == a["trailer_youtube_id"]:
                    a["trailer_ok"] = o["trailer_ok"]
        except (ValueError, KeyError):
            pass

    anime = list(seen.values())
    OUT.write_text(json.dumps(anime, ensure_ascii=False, indent=1), encoding="utf-8")
    with_trailer = sum(1 for a in anime if a["trailer_youtube_id"])
    no_mal = sum(1 for a in anime if a["mal_id"] < 0)
    print(f"wrote {OUT.name}: {len(anime)} anime, {with_trailer} with a YouTube trailer id, "
          f"{no_mal} without idMal ({time.monotonic() - t0:.1f}s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
