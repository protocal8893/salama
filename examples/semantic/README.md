# Semantic anime search: an AI model behind an API

**Internal testing only.** This example uses the anime data of `../anime/seed` (AniList), which must
not be published.

You type what a story is about, in Thai or English ("อนิเมะเศร้าเรื่องเพื่อนที่จากไป", "giant monsters
attack humanity behind walls"), and the API finds the anime whose description means the same thing.
There is also "anime similar to this one". This tests what the anime site does not: a handler that
spends its time in a CPU-heavy Python library (PyTorch) rather than waiting for a database.

| file | what |
|---|---|
| `embed.py` | the model: `paraphrase-multilingual-MiniLM-L12-v2` (sentence-transformers on PyTorch, 50+ languages, 384 numbers per text), or `SEM_MODEL=hash`, a tiny stand-in for tests |
| `catalog.py` | the 250 anime, their embeddings (computed once, cached in `emb-*.npy`), search with numpy |
| `routes.py` | the API, written once for both frameworks; `SEM_HANDLER=def` or `async` |
| `app_velo.py`, `app_fastapi.py` | the two servers (`SEM_CACHE=1` turns on a response cache) |
| `test_semantic.py` | 68 checks on both frameworks, def/async, cache on/off; `--model` adds checks with the real model |
| `bench.py` | `model`: the model alone; `server`: 12 server setups under load with `oha` |

## API

| | |
|---|---|
| `GET /api/search/semantic?q=...&k=10&mode=semantic` | the `k` anime (1-50) closest in meaning to `q` (1-500 characters); `mode=hybrid` also counts words of `q` found in titles |
| `GET /api/similar/{id}?k=10` | the anime closest to this one (itself left out) |
| `GET /api/health` | number of anime, model, embedding size |

## Run it

The model (about 470 MB) is downloaded once into `models/` (not in git). It needs PyTorch (CPU),
sentence-transformers and numpy; all of them have wheels for Python 3.14 and 3.14t on Windows.

```sh
python app_velo.py 8010                         # about 35-60 s to load the model, then ready
uvicorn app_fastapi:app --port 8011             # the FastAPI version
python test_semantic.py                         # quick tests with the stand-in model
python test_semantic.py --model                 # also with the real model
```

## Results

Windows 10, i7-10510U (4 cores / 8 threads, laptop), 20 Dec 2026. `bench.py`: 16 clients at once for 15 s,
the same Thai query each time; the model runs on the CPU with 1 PyTorch thread per call (the server's
threads give the parallelism).

**The model alone** (no server; threads in one process calling it at once):

| threads | 3.14 (GIL) | 3.14t (free-threaded) |
|---|---|---|
| 1 | 42.8 queries/s | 25.6 |
| 2 | 58.8 | 46.8 |
| 4 | 63.0 | 80.8 |
| 8 | 58.9 | **94.8** |

**Through the API** (no cache: every request runs the model):

| setup | req/s | p50 | p99 | CPU (cores) | RAM |
|---|---|---|---|---|---|
| veloapi, 3.14, 1 process, `def` | 57.4 | 279 ms | 454 ms | 2.8 | 1.2 GB |
| veloapi, 3.14, 1 process, `async def` | 56.2 | 285 ms | 392 ms | 2.8 | 1.2 GB |
| veloapi, 3.14t, 1 process, `def` | **107.6** | 141 ms | 293 ms | 6.4 | 1.4 GB |
| veloapi, 3.14t, 1 process, `async def` | 101.8 | 131 ms | 469 ms | 6.7 | 1.4 GB |
| FastAPI, 3.14, 1 process, `def` | 50.5 | 317 ms | 390 ms | 2.5 | 1.2 GB |
| FastAPI, 3.14, 1 process, `async def` | 52.1 | 309 ms | 423 ms | 2.7 | 1.2 GB |
| FastAPI, 3.14t, 1 process, `def` | 101.4 | 139 ms | 362 ms | 6.8 | 1.3 GB |
| veloapi, 3.14, 2 processes | 50.6 / 67.2 | | | 4.3-4.7 | 2.3 GB |
| FastAPI, 3.14, 2 processes | 47.2 / 63.4 | | | 3.8-4.7 | 2.4 GB |

The two-process rows were run in pairs (veloapi, FastAPI, veloapi, FastAPI) after the others; the
laptop was hot by then and both were slower the first time. Single runs vary by about ±20% on this machine.

**With the response cache** (the same query again: answered without running the model):

| setup | req/s | p50 | p99 |
|---|---|---|---|
| veloapi, 3.14, cache in Rust | 32,980 | 0.4 ms | 1.6 ms |
| veloapi, 3.14t, cache in Rust | 22,202 | 0.5 ms | 3.2 ms |
| FastAPI, 3.14, cache middleware in Python | 2,542 | 4.8 ms | 23.9 ms |

**What this shows**

- With an AI model in the handler, the model is the cost (about 50 ms of CPU per query); veloapi
  and FastAPI are within the noise of each other. A faster framework does not help here.
- Free-threaded Python is what helps: one 3.14t process serves about **2x** as many queries as one
  3.14 process, with the same memory. On 3.14 the GIL limits one process to about 60 queries/s,
  and more processes cost about 1.2 GB of memory each (each loads its own copy of PyTorch and the model).
- `def` vs `async def` (the model in `asyncio.to_thread`) makes no real difference.
- Repeated queries: veloapi's cache answers from Rust, about 13x the requests/s of a cache written in
  Python on FastAPI, and it costs nothing to turn on (`cache=300` on the route).
- PyTorch worked on 3.14t with many threads calling the same model at once: the answers stayed the
  same under load (checked after every run), no lock was needed.
- Search quality: good in English and on clear Thai descriptions (Frieren, Attack on Titan); weaker
  on short or indirect Thai queries ("a boy who wants to be a pirate" does not find One Piece). A
  bigger multilingual model would do better at a higher CPU cost.
- Start-up: 25-75 s per process on this laptop (importing PyTorch, loading the model). The model is
  loaded in the lifespan, so a `workers=N` master does not load a copy it never uses.
