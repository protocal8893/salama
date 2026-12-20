"""The anime catalogue and its embedding index (shared by the veloapi and FastAPI apps).

Data: ../anime/seed/anime.json (AniList/Jikan, internal testing only, not in git).
Embeddings are computed once and cached in a .npy file next to this one (not in git).
"""
import ast
import hashlib
import json
import os
import threading
from pathlib import Path

import numpy as np

from embed import Embedder, get_embedder

HERE = Path(__file__).resolve().parent
SEED = Path(os.environ.get("SEM_SEED", HERE.parent / "anime" / "seed" / "anime.json"))


def _list(v) -> list[str]:
    if isinstance(v, list):
        return v
    try:
        x = ast.literal_eval(v) if v and v != "None" else []
        return list(x) if isinstance(x, (list, tuple)) else []
    except (ValueError, SyntaxError):
        return []


def _num(v, kind=float):
    try:
        return kind(v)
    except (TypeError, ValueError):
        return None


def load_anime() -> list[dict]:
    if not SEED.exists():
        raise SystemExit(f"{SEED} not found: fetch the seed data first (see ../anime/seed/README.md)")
    rows = json.loads(SEED.read_text(encoding="utf-8"))
    out = []
    for r in rows:
        out.append({
            "id": int(r["anilist_id"] or r["mal_id"]),
            "title": r["title"],
            "title_english": None if r.get("title_english") in (None, "None") else r["title_english"],
            "year": _num(r.get("year"), int),
            "score": _num(r.get("score")),
            "genres": _list(r.get("genres")),
            "themes": _list(r.get("themes")),
            "synopsis": r.get("synopsis") or "",
            "poster_url": r.get("poster_url"),
        })
    return out


def document(a: dict) -> str:
    """The text that is embedded for one anime."""
    names = a["title"] + (f" ({a['title_english']})" if a["title_english"] else "")
    tags = ", ".join(a["genres"] + a["themes"])
    return f"{names}. {tags}. {a['synopsis']}"[:2000]


class Index:
    """Normalised embedding matrix of the catalogue; cosine similarity is a dot product."""

    def __init__(self, embedder: Embedder | None = None):
        self.embedder = embedder or get_embedder()
        self.anime = load_anime()
        self.by_id = {a["id"]: i for i, a in enumerate(self.anime)}
        docs = [document(a) for a in self.anime]
        key = hashlib.sha1((self.embedder.name + "\n" + "\n".join(docs)).encode()).hexdigest()[:16]
        cache = HERE / f"emb-{key}.npy"
        if cache.exists():
            self.matrix = np.load(cache)
        else:
            self.matrix = self.embedder.encode(docs)
            tmp = cache.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp.npy")
            np.save(tmp, self.matrix)
            os.replace(tmp, cache)  # several workers may build it at once
        self.lower_titles = [(a["title"] + " " + (a["title_english"] or "")).lower() for a in self.anime]

    def card(self, i: int, score: float) -> dict:
        a = self.anime[i]
        return {"id": a["id"], "title": a["title"], "title_english": a["title_english"], "year": a["year"],
                "genres": a["genres"], "score": a["score"], "poster_url": a["poster_url"],
                "similarity": round(float(score), 4)}

    def top(self, scores: np.ndarray, k: int, skip: int | None = None) -> list[dict]:
        if skip is not None:
            scores = scores.copy()
            scores[skip] = -np.inf
        k = min(k, len(scores) - (skip is not None))
        part = np.argpartition(-scores, k - 1)[:k]
        order = part[np.argsort(-scores[part], kind="stable")]
        return [self.card(int(i), scores[i]) for i in order]

    def search(self, q: str, k: int, hybrid: bool = False) -> list[dict]:
        scores = self.matrix @ self.embedder.encode([q])[0]
        if hybrid:  # words of the query that appear in a title count extra
            words = [w for w in q.lower().split() if len(w) > 2]
            if words:
                bonus = np.array([sum(w in t for w in words) / len(words) for t in self.lower_titles], dtype=np.float32)
                scores = scores + 0.3 * bonus
        return self.top(scores, k)

    def similar(self, anime_id: int, k: int) -> list[dict] | None:
        i = self.by_id.get(anime_id)
        if i is None:
            return None
        return self.top(self.matrix @ self.matrix[i], k, skip=i)


_index: Index | None = None
_lock = threading.Lock()


def index() -> Index:
    """The process's index, built on first use (thread-safe)."""
    global _index
    if _index is None:
        with _lock:
            if _index is None:
                _index = Index()
    return _index
