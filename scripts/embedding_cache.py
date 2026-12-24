"""A store of embedding vectors keyed by text, shared by every index built
from it.

The bullet and skill indexes used to be rebuilt from scratch whenever their
source changed: one new skill name shifted every row after it in the sorted
list, so all ~2,250 names were re-embedded (113 API calls, about 38
minutes), and one edited bullet re-embedded all ~820 (about 14 minutes).
Here each text is embedded once. A refresh embeds only the texts the cache
lacks, then assembles the index matrix from it in whatever order the index
needs, so the .npy/.meta files keep their format and nothing that reads
them changes.

Keys are the text with whitespace collapsed and case folded ("Salesforce
CRM" and "salesforce  crm" share a vector). One cache per model and
dimension: vectors from different models live in different spaces. The
cache sits beside the indexes it feeds, in the profile's knowledge base.
"""

import json
import os
import sys
import time
from typing import Callable

import numpy as np
import profile_paths
from atomic_write import atomic_write

_REAL_PROFILES_DIR = os.path.abspath(profile_paths.PROFILES_DIR)


def _real_profile_under_test(base: str) -> bool:
    """True when a test would read or write a cache inside the developer's
    own profiles/ folder (same signal as db._is_unisolated_test_write). A
    test's fake vectors must never land in the real cache, and real cached
    vectors must never change what a test's mocked embedder is asked for."""
    if "unittest" not in sys.modules:
        return False
    return (
        os.path.abspath(base)
        .casefold()
        .startswith(_REAL_PROFILES_DIR.casefold() + os.sep)
    )


def cache_key(text: str) -> str:
    """The cache key for a text: whitespace collapsed, case folded."""
    return " ".join(str(text).split()).casefold()


def cache_base(index_dir: str, family: str, dim: int) -> str:
    """Path, without extension, of the cache for one model family and
    dimension in index_dir."""
    return os.path.join(index_dir, f"embedding_cache_{family}_d{dim}")


class VectorCache:
    """Text-keyed vectors for one model and dimension, stored as
    <base>.npy (rows) and <base>.keys.json (the key of each row, in order).
    Rows are only ever appended, so a key list and matrix cut off by an
    interrupted write still agree on their common prefix."""

    def __init__(self, base: str, model: str, dim: int):
        self.base = base
        self.model = model
        self.dim = dim
        self.keys: list = []
        self.rows: list = []
        self._index: dict = {}
        # Under a test, a cache in the real profile is memory-only and starts empty.
        self._memory_only = _real_profile_under_test(base)
        if not self._memory_only:
            self._load()

    @property
    def _npy(self) -> str:
        return self.base + ".npy"

    @property
    def _keys_path(self) -> str:
        return self.base + ".keys.json"

    def _read_disk(self) -> tuple:
        """(keys, matrix) on disk, or ([], None) when missing, unreadable or
        built by another model or dimension."""
        try:
            with open(self._keys_path, "r", encoding="utf-8") as f:
                header = json.load(f)
            matrix = np.load(self._npy)
        except (OSError, ValueError):
            return [], None
        if header.get("model") != self.model or header.get("dim") != self.dim:
            return [], None
        if matrix.ndim != 2 or matrix.shape[1] != self.dim:
            return [], None
        keys = list(header.get("keys", []))
        n = min(len(keys), len(matrix))
        return keys[:n], matrix[:n]

    def _load(self) -> None:
        keys, matrix = self._read_disk()
        for key, row in zip(keys, matrix if matrix is not None else []):
            self._put(key, row)

    def _put(self, key: str, row) -> None:
        if key in self._index:
            return
        self._index[key] = len(self.keys)
        self.keys.append(key)
        self.rows.append(np.asarray(row, dtype=np.float32))

    def __contains__(self, text: str) -> bool:
        return cache_key(text) in self._index

    def missing(self, texts: list) -> list:
        """The texts the cache lacks, each once, in first-seen order."""
        seen, out = set(), []
        for text in texts:
            key = cache_key(text)
            if key not in self._index and key not in seen:
                seen.add(key)
                out.append(text)
        return out

    def add(self, texts: list, vectors) -> None:
        """Stores one vector per text (in memory until save())."""
        if len(texts) != len(vectors):
            raise ValueError(
                f"{len(texts)} texts but {len(vectors)} vectors -- refusing to misalign the cache."
            )
        for text, vector in zip(texts, vectors):
            self._put(cache_key(text), vector)

    def matrix_for(self, texts: list) -> np.ndarray:
        """The vectors for texts, one row each, in order. Raises KeyError
        naming the first text the cache lacks."""
        rows = []
        for text in texts:
            key = cache_key(text)
            if key not in self._index:
                raise KeyError(f"not in the embedding cache: {text[:80]!r}")
            rows.append(self.rows[self._index[key]])
        return np.array(rows, dtype=np.float32).reshape(len(rows), self.dim)

    def save(self) -> None:
        """Writes the cache, first taking in rows another process saved
        since this one loaded, so two writers never drop each other's work."""
        if self._memory_only:
            return
        disk_keys, disk_matrix = self._read_disk()
        merged = VectorCache.__new__(VectorCache)
        merged.base, merged.model, merged.dim = self.base, self.model, self.dim
        merged.keys, merged.rows, merged._index = [], [], {}
        merged._memory_only = False
        for key, row in zip(disk_keys, disk_matrix if disk_matrix is not None else []):
            merged._put(key, row)
        for key, row in zip(self.keys, self.rows):
            merged._put(key, row)
        self.keys, self.rows, self._index = merged.keys, merged.rows, merged._index

        os.makedirs(os.path.dirname(self.base) or ".", exist_ok=True)
        matrix = np.array(self.rows, dtype=np.float32).reshape(len(self.rows), self.dim)
        tmp = self._npy + ".tmp.npy"
        np.save(tmp, matrix)
        os.replace(tmp, self._npy)
        with atomic_write(self._keys_path) as f:
            json.dump({"model": self.model, "dim": self.dim, "keys": self.keys}, f)


def embed_missing(
    cache: VectorCache,
    texts: list,
    embed_fn: Callable[[list], list],
    batch_size: int,
    sleep_seconds: float = 0,
    on_batch: Callable[[int, int], None] | None = None,
) -> int:
    """Embeds the texts the cache lacks, batch_size per call, saving the
    cache after every batch so an interrupted run picks up where it
    stopped. on_batch(done, total) reports progress. Returns how many
    texts were embedded."""
    todo = cache.missing(texts)
    for start in range(0, len(todo), batch_size):
        batch = todo[start : start + batch_size]
        cache.add(batch, embed_fn(batch))
        cache.save()
        if on_batch:
            on_batch(start + len(batch), len(todo))
        if start + batch_size < len(todo) and sleep_seconds:
            time.sleep(sleep_seconds)
    return len(todo)
