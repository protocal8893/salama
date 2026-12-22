# Yomu: manga reading test site on veloapi

**Internal testing only.** Titles, descriptions, covers and banners come from AniList (see
`seed/NOTICE.md`); readers, bookmarks and progress are made up. The reader pages are **generated
placeholders** (`gen_pages.py`), never scans of real manga. Do not put this site on the public internet
or the `seed/` folder in a repository.

**ใช้ทดสอบภายในเท่านั้น** ข้อมูลเรื่องและรูปปกมาจาก AniList หน้ามังงะที่อ่านเป็นภาพจำลองที่สร้างขึ้นเอง
ห้ามเปิดเว็บนี้สู่สาธารณะ และห้าม commit โฟลเดอร์ `seed/`

The point of this example is images: a chapter is 16–24 large pages, and many readers at once means
a lot of image traffic. veloapi serves pages through `app.images()` (resized to the reader's width,
AVIF/WebP picked from the browser's `Accept`, cached); the FastAPI version serves the original JPEGs
with `StaticFiles`, as a typical FastAPI site would.

| file | what |
|---|---|
| `fetch_manga.py` | ~200 popular manga from AniList into `seed/` (manga.json, covers/, banners/) |
| `gen_pages.py` | placeholder manga pages: `python gen_pages.py seed/pages 400` (needs Pillow) |
| `load_db.py` | build the database (`--users N` adds made-up readers); SQLite or Postgres via `MANGA_DB` |
| `queries.py`, `routes.py` | SQL and the API, written once for both frameworks |
| `pages.py` | which page file each chapter page uses, and image URLs for each mode |
| `app_velo.py`, `app_fastapi.py` | the two servers (ports 8100 and 8101 by default) |
| `web/` | front end: home, browse/search, manga page, reader (scroll or page-by-page), bookshelf, history |
| `test_manga.py` | 73 checks on both servers, plus "same answer" for the public GET routes |
| `run_bench.py` | image-heavy load test with `oha` |

## Run it / วิธีรัน

```sh
python fetch_manga.py                 # once (or unzip manga-seed.zip into seed/)
python gen_pages.py seed/pages 400    # once, ~1 minute
python load_db.py --users 2000        # SQLite file manga.db
python app_velo.py                    # http://127.0.0.1:8100
uvicorn app_fastapi:app --port 8101   # same site on FastAPI
python test_manga.py
```

Environment: `MANGA_DB` (file or postgresql:// URL), `MANGA_CACHE=0` (veloapi response cache off),
`WORKERS=N`, `MANGA_REMOTE_COVERS=0` (no fetching covers from AniList).

## Linux results (4 cores, client on the same machine, SQLite, 64 connections)

| | veloapi 3.14t (1 process) | veloapi 3.14 (4 workers) | FastAPI 3.14 (4 workers) | FastAPI 3.14 (1) |
|---|---|---|---|---|
| reader pages, req/s | 45,346 | **82,606** | 2,475 | 350 |
| bytes per page | 80 KB (AVIF) | 70 KB (AVIF) | 423 KB (JPEG) | 423 KB |
| page p99 | 3.7 ms | 3.0 ms | 54 ms | 255 ms |
| chapter API, cache on | 122,989 | 164,954 | 14,807 (no cache) | 5,590 |
| chapter API, cache off | 37,815 | 41,406 | 16,574 | |
| home API, cache on | 123,137 | 190,708 | 3,100 (no cache) | 771 |
| home API, cache off | 2,594 | 3,832 | 3,164 | |

- First view of a page costs a conversion (about 18–24 pages/s on this machine, ~66 CPU-seconds for 400
  pages); after that it is served from memory or the disk cache.
- Pages are 5–6x smaller, so a reader on a phone network loads a chapter about 5x faster too.
- With the cache off, the home page is bound by Python work in the route (42 cards); there veloapi is only
  ~1.2x FastAPI and its p99 is higher. The chapter API is ~2.5x.
