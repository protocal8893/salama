# Anime demo seed data

Seed data for the internal test anime site. Read `NOTICE.md` first: the fetched data is for internal
testing only and must not be published.

Run from this folder with any Python 3.10+ (standard library only), in order:

```sh
python fetch_anilist.py    # 250 most popular anime from the AniList GraphQL API -> anime.json
python check_trailers.py   # YouTube oEmbed check -> trailer_ok in anime.json, fallback_videos.json
python generate.py         # synthetic episodes/users/reviews/comments/history -> generated.json
```

`fetch_jikan.py` (Jikan v4 / MyAnimeList) writes the same `anime.json` schema and is kept as an
alternative for when `api.jikan.moe` is reachable; use it instead of `fetch_anilist.py`, not both.

Options:

- `fetch_anilist.py --pages N` (50 anime per page, default 5), `--refresh` to ignore cached pages
  (`.cache/anilist-page-N.json`). Requests are at least 2 s apart; HTTP 429 honours `Retry-After`,
  and 5xx/timeouts back off exponentially (6 tries).
- `fetch_jikan.py --pages N` (25 per page, default 10), `--refresh`. Under 2 requests per second.
- `check_trailers.py --refresh` re-checks every video (results cached in `.cache/oembed.json`).
  A trailer counts as usable when oEmbed returns HTTP 200. Fallback Blender open movies are kept only
  when oEmbed reports an official Blender channel and a matching title.
- `generate.py --seed N` (default 42). Same seed and inputs give the same output and ids.

AniList mapping notes: `mal_id` is AniList's `idMal` (negative AniList id when missing, so ids stay
unique), `anilist_id` is kept too, `score` = averageScore / 10, `members` = AniList popularity (user
count), `popularity` = position in the popularity order, `scored_by`/`rank`/`rating`/`airing_day` are
null, `duration` is "N min per ep" (plus `duration_min`), `source` is `"anilist"`.

Files:

| file | committed | content |
|---|---|---|
| `anime.json` | no (.gitignore) | anime from AniList (or Jikan), plus `trailer_ok` |
| `fallback_videos.json` | yes | verified Blender open movies (CC-BY) used when a trailer is unavailable |
| `generated.json` | no (.gitignore) | `episodes`, `users`, `reviews`, `comments`, `watch_history`, `watchlists` |
| `.cache/` | no (.gitignore) | raw API pages and oEmbed results |

Episodes use the anime's own trailer as their video when `trailer_ok` is true, otherwise a fallback
video picked by `mal_id`. Popular anime (more members) get more reviews, comments and views.
