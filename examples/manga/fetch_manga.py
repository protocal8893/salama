"""~200 popular manga from the AniList GraphQL API: manga.json, covers/, banners/.
Internal testing only, see seed/NOTICE.md. Safe to run again: files already there are kept."""
import html, json, re, sys, time, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent / "seed"  # gitignored: internal data only
HERE.mkdir(exist_ok=True)
UA = {"User-Agent": "manga-demo-seed/0.1"}
QUERY = """query ($page: Int) { Page(page: $page, perPage: 50) { pageInfo { hasNextPage }
  media(type: MANGA, format_in: [MANGA, ONE_SHOT], sort: POPULARITY_DESC, isAdult: false) {
    id idMal title { romaji english native } description(asHtml: false) format status countryOfOrigin
    chapters volumes genres tags { name category rank isMediaSpoiler isAdult } averageScore popularity
    startDate { year month day } endDate { year month day } siteUrl bannerImage coverImage { extraLarge large color }
    staff(perPage: 12, sort: RELEVANCE) { edges { role node { name { full native } } } } } } }"""


def request(req):
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code != 429 and e.code < 500:
                raise
            time.sleep(max(2 ** attempt, int(e.headers.get("Retry-After") or 0)))
        except OSError:
            time.sleep(2 ** attempt)
    raise RuntimeError("gave up")


def date(d):
    return f"{d['year']:04d}-{d.get('month') or 1:02d}-{d.get('day') or 1:02d}" if d and d.get("year") else None


def text(s):
    s = re.sub(r"<[^>]+>", "", re.sub(r"<br\s*/?>", "\n", s or "", flags=re.I))
    return re.sub(r"\n{3,}", "\n\n", html.unescape(s)).strip() or None


def convert(m, rank):
    tags = sorted((t for t in m["tags"] if not t["isMediaSpoiler"] and not t["isAdult"]), key=lambda t: -(t["rank"] or 0))
    authors = [{"name": e["node"]["name"]["full"], "name_native": e["node"]["name"]["native"], "role": e["role"]}
               for e in m["staff"]["edges"] if re.match(r"(Story|Art|Original (Creator|Story))\b(?! Assist)", e["role"] or "")]
    t, c = m["title"], m["coverImage"]
    return {"id": m["id"], "mal_id": m["idMal"], "title": t["romaji"], "title_english": t["english"], "title_native": t["native"],
            "description": text(m["description"]), "format": m["format"], "status": m["status"], "country": m["countryOfOrigin"],
            "chapters": m["chapters"], "volumes": m["volumes"], "genres": m["genres"], "tags": [x["name"] for x in tags[:6]],
            "demographics": [x["name"] for x in tags if x["category"] == "Demographic"], "start_date": date(m["startDate"]),
            "end_date": date(m["endDate"]), "average_score": m["averageScore"], "popularity": m["popularity"], "popularity_rank": rank,
            "authors": authors, "cover_extra_large": c["extraLarge"], "cover_large": c["large"], "cover_color": c["color"],
            "banner_url": m["bannerImage"], "site_url": m["siteUrl"]}


def image(folder, mid, urls):
    """Relative path of the saved image, or an error."""
    done = [p for p in (HERE / folder).glob(f"{mid}.*") if p.suffix != ".tmp"]
    if done:
        return f"{folder}/{done[0].name}"
    err = "no URL"
    for u in filter(None, urls):
        if not (urlparse(u).hostname or "").endswith("anilist.co"):
            err = "unexpected host"
            continue
        try:
            b = request(urllib.request.Request(u, headers=UA))
            ext = "jpg" if b[:3] == b"\xff\xd8\xff" else "png" if b[:4] == b"\x89PNG" else "webp" if b[8:12] == b"WEBP" else "gif" if b[:3] == b"GIF" else None
            if ext is None:
                raise ValueError("not an image")
            tmp = HERE / folder / f"{mid}.tmp"
            tmp.write_bytes(b)
            tmp.replace(HERE / folder / f"{mid}.{ext}")
            return f"{folder}/{mid}.{ext}"
        except Exception as e:
            err = repr(e)
    return RuntimeError(err)


manga = {}
for page in range(1, 5):
    body = json.dumps({"query": QUERY, "variables": {"page": page}}).encode()
    cached = HERE / ".cache" / f"page-{page}.json"
    if cached.exists():
        d = json.loads(cached.read_text(encoding="utf-8"))
    else:
        time.sleep(2.5)
        d = json.loads(request(urllib.request.Request("https://graphql.anilist.co", body, {**UA, "Content-Type": "application/json", "Accept": "application/json"})))
        if not d.get("errors"):
            cached.parent.mkdir(exist_ok=True)
            cached.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    print("page", page, flush=True)
    if d.get("errors"):
        sys.exit(str(d["errors"]))
    for m in d["data"]["Page"]["media"]:
        manga.setdefault(m["id"], convert(m, len(manga) + 1))
rows = list(manga.values())
failed = []
for folder in ("covers", "banners"):
    (HERE / folder).mkdir(exist_ok=True)
with ThreadPoolExecutor(4) as pool:
    covers = list(pool.map(lambda r: image("covers", r["id"], [r["cover_extra_large"], r["cover_large"]]), rows))
    banners = list(pool.map(lambda r: image("banners", r["id"], [r["banner_url"]]) if r["banner_url"] else None, rows))
for r, c, b in zip(rows, covers, banners):
    for k, v in (("cover_file", c), ("banner_file", b)):
        if isinstance(v, Exception):
            failed.append((r["id"], k, str(v)))
            v = None
        r[k] = v
(HERE / "manga.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
n = lambda k: sum(1 for r in rows if r[k])
print(len(rows), "manga;", {k: n(k) for k in ("cover_file", "banner_url", "banner_file", "authors", "description", "chapters", "average_score", "title_english")}, "failed:", failed)
print([(r["title"], [a["name"] for a in r["authors"]], r["tags"]) for r in rows[:3]])
