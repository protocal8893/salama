# Hanabi: anime test site on salama

**Internal testing only.** The anime data comes from AniList and the users, reviews and comments are
made up (see `seed/NOTICE.md`). Do not put this site on the public internet or the data in a public repo.

A realistic test application for salama: a JSON API with 26 endpoints, a plain HTML/JS front end
served by the same server, and the same API on FastAPI for comparison. Both frameworks run the same
route code (`routes.py`) and the same SQL (`queries.py`).

| file | what |
|---|---|
| `seed/` | fetch AniList data, check trailers, generate users/reviews/comments (run once, see its README) |
| `load_db.py` | create the database and load the seed data (`--scale` for a bigger load-test set) |
| `db.py` | Postgres (asyncpg) or SQLite, chosen by `ANIME_DB` |
| `queries.py` | every SQL statement |
| `routes.py` | the API, written once in FastAPI style: `make_router(salama)` or `make_router(fastapi)` |
| `auth.py` | password hashing and JWT (standard library) |
| `app_salama.py`, `app_fastapi.py` | the two servers |
| `web/` | front end: home, browse/search, anime page, watch page (YouTube player, progress, comments), schedule, login/register, my list/history |
| `test_anime.py` | 128 checks: both servers, plus "both give the same answer" for 24 GET requests |
| `loadtest/run_load.py` | realistic mixed load test with `oha` |

## Run it

From this folder (`examples/anime`), with the prototype's virtual environment:

```sh
python load_db.py                      # SQLite file anime.db (a few seconds)
python app_salama.py 8000                # open http://127.0.0.1:8000  (API docs: /docs)
uvicorn app_fastapi:app --port 8001    # the FastAPI version, same site
```

Every seeded user has the password `demo1234` (for example `malee_senpai001`); or register a new one.

Response cache: `app_salama.py` caches the public read endpoints listed in `routes.CACHE_TTL`
(`ANIME_CACHE=0` turns it off). `app_fastapi.py` has no cache by default; `ANIME_CACHE=1` adds a
simple in-process cache with the same rules, for fair comparisons. Load test: `--mix read` runs
only public reads; the result shows the cache hit rate.

Database driver: with a Postgres `ANIME_DB`, `ANIME_DRIVER=rust` uses `salama.Postgres` (one
Rust pool per process, size `ANIME_RUST_POOL`, default 20) instead of asyncpg (one pool per event
loop). It works for both apps; on salama, rows that go out unchanged (/me, continue-watching,
genres, studios) are encoded to JSON in Rust.

The site's own endpoints have no N+1 queries (they join). `python loadtest/nplus1.py` shows what such
queries cost on this data, on a page made for it. `ANIME_BATCH=1` (salama with the Rust driver) lets
requests that arrive together share the "does this anime/episode exist" lookup. At 64 connections that
took about 1.7-2.1 queries per request down to 1.1-1.4, with no clear change in requests/s, so it is off.

Login tokens are signed with `ANIME_SECRET`. Without it each run makes a random secret (shared by
its worker processes), so logins end when the server restarts; set it to keep them. The web page
sends the token only to personal endpoints (`/me...`, `/anime/{id}`, episodes, writes), so public
pages come from the response cache for logged-in users too.

Passwords are hashed with scrypt (`ANIME_SCRYPT`, default `16384,8,1`: about 0.2 s and 16 MiB
per hash on the i7-10510U test laptop). OWASP's minimum (`131072,8,1`, 128 MiB) took 1.0-1.6 s
there, so it is not the default; set `ANIME_SCRYPT=131072,8,1` to use it. Older PBKDF2 hashes (and
hashes with an older scrypt cost) still work and are replaced at the user's next login.

`/api/stats` is cached for 60 s and is deliberately not dropped after a review or comment: its
counts may be up to a minute old. Dropping it on every write lowered the cache hit rate.

One review per user and anime: posting again replaces it (UNIQUE index `reviews_user_anime`).
A database made before this change gets the index at startup; if it has duplicate reviews the
server says so, and `python migrate.py --apply` keeps the newest of each. Login allows
`ANIME_LOGIN_ATTEMPTS` (default 5) failed attempts per account in 15 minutes, then answers 429
(per process). SQLite writes run in a thread so a write waiting for the lock does not stop the
event loop.

Robustness checks: `python loadtest/abuse.py PORT --pid SERVER_PID` (oversized and malformed
requests, path traversal, slow clients, fuzz), `python loadtest/soak.py --minutes 10 ...` (memory,
handles and threads over a long load test) and `python loadtest/resilience.py PORT` (1,200
connections, then Postgres stopped and started under load).

Postgres on Windows without installing anything (no service, no admin): unpack the official
EnterpriseDB zip (`postgresql-16.16-1-windows-x64-binaries.zip`, folders `pgsql/bin`, `pgsql/lib`,
`pgsql/share`) into `.pg/`, then `./pg_start.ps1` (first run creates `.pg/data`, the user bench and the
databases bench and anime) and `./pg_stop.ps1` when done. Test-only passwords, 127.0.0.1 only.

Postgres instead of SQLite (database `anime` must exist):

```sh
export ANIME_DB=postgresql://bench:bench@127.0.0.1:5432/anime     # PowerShell: $env:ANIME_DB = "..."
python load_db.py
python app_salama.py 8000
```

Several processes (Python with the GIL): `WORKERS=4 python app_salama.py`, or
`salama run app_salama.py:app --workers 4`. Free-threaded Python: one process,
`LOOPS=4 python app_salama.py` (async handlers run on 4 event-loop threads).

## Tests and load test

```sh
python test_anime.py
python load_db.py --scale 12 --users 20000 --history 1000000      # with ANIME_DB=anime-big.db
python loadtest/run_load.py --server salama-workers --db anime-big.db
python loadtest/run_load.py --server fastapi --workers 4 --db anime-big.db
```

The load test runs five kinds of traffic at once (browse 40%, watch 25%, search 15%, saving watch
progress 15%, posting comments 5%) and reports requests/s, p50/p95/p99, errors, CPU and memory.
