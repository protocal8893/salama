"""Sentence embeddings.

SEM_MODEL picks the model:
  * a Hugging Face model name or a local folder (default: paraphrase-multilingual-MiniLM-L12-v2,
    stored under ./models): sentence-transformers on PyTorch, works on Python 3.14 and 3.14t
  * "hash": a tiny stand-in (hashed character trigrams, numpy only) for tests without the model;
    it finds shared words, not meaning

SEM_TORCH_THREADS: PyTorch threads per encode call (default 1: the server's own threads give the
parallelism; raise it for a single client).
"""
import os
import threading
import zlib
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
DEFAULT_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"


class Embedder:
    name = "base"
    dim = 0

    def encode(self, texts: list[str]) -> np.ndarray:
        """float32 array (len(texts), dim), rows of length 1."""
        raise NotImplementedError


class HashEmbedder(Embedder):
    name = "hash-384"
    dim = 384

    def encode(self, texts: list[str]) -> np.ndarray:
        out = np.zeros((len(texts), self.dim), dtype=np.float32)
        for row, t in enumerate(texts):
            t = f"  {t.lower()}  "
            for i in range(len(t) - 2):
                h = zlib.crc32(t[i:i + 3].encode())
                out[row, h % self.dim] += 1.0 if h & 0x80000000 else -1.0
        n = np.linalg.norm(out, axis=1, keepdims=True)
        return out / np.maximum(n, 1e-9)


class SentenceTransformerEmbedder(Embedder):
    def __init__(self, model: str):
        os.environ.setdefault("HF_HOME", str(HERE / "models" / "hf"))
        os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
        os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")
        import torch
        from sentence_transformers import SentenceTransformer

        torch.set_num_threads(int(os.environ.get("SEM_TORCH_THREADS", "1")))
        self.torch = torch
        self.model = SentenceTransformer(model, device="cpu", cache_folder=str(HERE / "models"))
        self.model.eval()
        self.name = model
        self.dim = (getattr(self.model, "get_embedding_dimension", None) or self.model.get_sentence_embedding_dimension)()
        # Free-threaded Python: PyTorch modules are not documented as safe to call from many threads
        # at once with no GIL; SEM_ENCODE_LOCK=1 serialises calls if that turns out to be a problem.
        self.lock = threading.Lock() if os.environ.get("SEM_ENCODE_LOCK") == "1" else None

    def encode(self, texts: list[str]) -> np.ndarray:
        with self.torch.inference_mode():
            if self.lock is None:
                v = self.model.encode(texts, batch_size=32, convert_to_numpy=True, normalize_embeddings=True,
                                      show_progress_bar=False)
            else:
                with self.lock:
                    v = self.model.encode(texts, batch_size=32, convert_to_numpy=True, normalize_embeddings=True,
                                          show_progress_bar=False)
        return v.astype(np.float32, copy=False)


def get_embedder() -> Embedder:
    local = HERE / "models" / DEFAULT_MODEL.split("/")[-1]
    model = os.environ.get("SEM_MODEL") or (str(local) if local.is_dir() else DEFAULT_MODEL)
    if model == "hash":
        return HashEmbedder()
    return SentenceTransformerEmbedder(model)
