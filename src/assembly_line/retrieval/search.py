"""
Hybrid code search: BM25 (lexical) + vector similarity, fused with
Reciprocal Rank Fusion (RRF).

* Tokeniser splits identifiers (snake_case / camelCase), lowercases, drops
  Python keywords and stop words, and applies a light suffix stemmer so
  "reservation" / "reserved" / "reserve" meet.
* Embeddings:
    - default `HashingEmbedder`: sparse hashed word + character-trigram
      features. Zero dependencies, robust to identifier variations, but
      lexical rather than truly semantic.
    - `SentenceTransformerEmbedder`: used automatically when the environment
      variable EMBEDDING_MODEL is set and `sentence-transformers` is installed
      (e.g. EMBEDDING_MODEL=sentence-transformers/all-MiniLM-L6-v2).
"""
from __future__ import annotations

import keyword
import math
import os
import re
import zlib
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Protocol, Sequence

from assembly_line.retrieval.chunker import Chunk

_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*")
_CAMEL_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_STOP = {
    *keyword.kwlist, "self", "cls", "none", "true", "false", "the", "a", "an", "of", "to", "in",
    "on", "for", "and", "or", "is", "it", "be", "with", "when", "this", "that", "should", "can",
    "cannot", "not", "fix", "bug", "issue", "str", "int", "float", "dict", "list", "bool", "py",
    "args", "kwargs", "get", "set", "test", "tests", "assert",
}
_SUFFIXES = ("ations", "ation", "ments", "ment", "ings", "ing", "ers", "er", "ed", "es", "s", "e")


def stem(word: str) -> str:
    for suffix in _SUFFIXES:
        if len(word) - len(suffix) >= 4 and word.endswith(suffix):
            return word[: -len(suffix)]
    return word


def tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    for raw in _WORD_RE.findall(text):
        for part in _CAMEL_RE.split(raw):
            word = part.lower()
            if len(word) < 2 or word in _STOP:
                continue
            tokens.append(stem(word))
    return tokens


# ── BM25 ─────────────────────────────────────────────────────────────────────

class BM25:
    def __init__(self, docs: Sequence[list[str]], k1: float = 1.5, b: float = 0.75) -> None:
        self.k1, self.b = k1, b
        self.tf = [Counter(d) for d in docs]
        self.len = [len(d) for d in docs]
        self.avgdl = (sum(self.len) / len(self.len)) if self.len else 0.0
        df: Counter[str] = Counter()
        for d in docs:
            df.update(set(d))
        n = len(docs)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}

    def scores(self, query: list[str]) -> list[float]:
        out = [0.0] * len(self.tf)
        q = [t for t in dict.fromkeys(query) if t in self.idf]
        for i, tf in enumerate(self.tf):
            norm = self.k1 * (1 - self.b + self.b * self.len[i] / (self.avgdl or 1))
            s = 0.0
            for t in q:
                f = tf.get(t, 0)
                if f:
                    s += self.idf[t] * f * (self.k1 + 1) / (f + norm)
            out[i] = s
        return out


# ── Embeddings ───────────────────────────────────────────────────────────────

class Embedder(Protocol):
    name: str

    def embed(self, texts: Sequence[str]) -> list: ...

    def similarity(self, a, b) -> float: ...


class HashingEmbedder:
    """Sparse hashed bag of words + character trigrams, L2-normalised."""

    name = "hashing-ngram"

    def __init__(self, dim: int = 2 ** 18) -> None:
        self.dim = dim

    def _vector(self, text: str) -> dict[int, float]:
        feats: Counter[str] = Counter()
        for tok in tokenize(text):
            feats[f"w:{tok}"] += 2.0
            padded = f"<{tok}>"
            for i in range(len(padded) - 2):
                feats[f"c:{padded[i:i + 3]}"] += 1.0
        vec: dict[int, float] = defaultdict(float)
        for feat, weight in feats.items():
            h = zlib.crc32(feat.encode("utf-8"))
            vec[h % self.dim] += weight if (h >> 31) & 1 == 0 else -weight
        norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
        return {k: v / norm for k, v in vec.items()}

    def embed(self, texts: Sequence[str]) -> list[dict[int, float]]:
        return [self._vector(t) for t in texts]

    @staticmethod
    def similarity(a: dict[int, float], b: dict[int, float]) -> float:
        if len(a) > len(b):
            a, b = b, a
        return sum(v * b.get(k, 0.0) for k, v in a.items())


class SentenceTransformerEmbedder:
    def __init__(self, model_name: str) -> None:
        from sentence_transformers import SentenceTransformer  # type: ignore

        self.model = SentenceTransformer(model_name)
        self.name = f"sentence-transformers:{model_name}"

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [list(map(float, v)) for v in self.model.encode(list(texts), normalize_embeddings=True)]

    @staticmethod
    def similarity(a: list[float], b: list[float]) -> float:
        return sum(x * y for x, y in zip(a, b))


def get_embedder() -> Embedder:
    model = os.environ.get("EMBEDDING_MODEL", "").strip()
    if model:
        try:
            return SentenceTransformerEmbedder(model)
        except Exception as exc:  # noqa: BLE001
            print(f"       [retrieval] EMBEDDING_MODEL unavailable ({exc}) — using hashing embedder")
    return HashingEmbedder()


# ── Fusion ───────────────────────────────────────────────────────────────────

def rrf(rankings: Sequence[Sequence[str]], k: int = 60, weights: Sequence[float] | None = None) -> dict[str, float]:
    """Reciprocal Rank Fusion: score(d) = Σ w_i / (k + rank_i(d))."""
    scores: dict[str, float] = defaultdict(float)
    for idx, ranking in enumerate(rankings):
        w = weights[idx] if weights else 1.0
        for rank, item in enumerate(ranking, start=1):
            scores[item] += w / (k + rank)
    return dict(scores)


@dataclass
class SearchHit:
    chunk: Chunk
    score: float
    signals: dict = field(default_factory=dict)


@dataclass
class FileHit:
    path: str
    score: float
    best_symbol: str
    signals: dict = field(default_factory=dict)


class HybridSearcher:
    def __init__(self, chunks: Sequence[Chunk], embedder: Embedder | None = None) -> None:
        self.chunks = list(chunks)
        self.embedder = embedder or get_embedder()
        # Path + symbol name are part of the indexed text: they carry strong intent.
        self._docs = [f"{c.path} {c.name}\n{c.text}" for c in self.chunks]
        self.bm25 = BM25([tokenize(d) for d in self._docs])
        self._vectors = self.embedder.embed(self._docs) if self.chunks else []

    def search(self, query: str, top_k: int = 10) -> list[SearchHit]:
        if not self.chunks:
            return []
        q_tokens = tokenize(query)
        bm25_scores = self.bm25.scores(q_tokens)
        q_vec = self.embedder.embed([query])[0]
        vec_scores = [self.embedder.similarity(q_vec, v) for v in self._vectors]

        ids = [c.id for c in self.chunks]
        bm25_rank = [ids[i] for i in sorted(range(len(ids)), key=lambda i: -bm25_scores[i]) if bm25_scores[i] > 0]
        vec_rank = [ids[i] for i in sorted(range(len(ids)), key=lambda i: -vec_scores[i]) if vec_scores[i] > 0]
        fused = rrf([bm25_rank, vec_rank])

        by_id = {c.id: (i, c) for i, c in enumerate(self.chunks)}
        bm25_pos = {cid: r for r, cid in enumerate(bm25_rank, 1)}
        vec_pos = {cid: r for r, cid in enumerate(vec_rank, 1)}
        hits = []
        for cid, score in sorted(fused.items(), key=lambda kv: -kv[1])[:top_k]:
            i, chunk = by_id[cid]
            hits.append(SearchHit(chunk, round(score, 6), {
                "bm25": round(bm25_scores[i], 4), "bm25_rank": bm25_pos.get(cid),
                "vector": round(vec_scores[i], 4), "vector_rank": vec_pos.get(cid),
            }))
        return hits

    def rank_files(self, query: str, top_k: int = 10) -> list[FileHit]:
        """File score = best chunk score + small bonus for further matching chunks."""
        per_file: dict[str, list[SearchHit]] = defaultdict(list)
        for hit in self.search(query, top_k=max(50, top_k * 5)):
            per_file[hit.chunk.path].append(hit)
        files = []
        for path, hits in per_file.items():
            score = hits[0].score + 0.25 * sum(h.score for h in hits[1:3])
            files.append(FileHit(path, round(score, 6), hits[0].chunk.name,
                                 {"chunks": [h.chunk.name for h in hits[:3]]}))
        files.sort(key=lambda f: -f.score)
        return files[:top_k]
