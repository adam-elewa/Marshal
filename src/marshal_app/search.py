from __future__ import annotations

import json
import logging
import threading
from collections import OrderedDict
from typing import Any, Literal
from urllib.parse import quote

import numpy as np

from .config import Settings
from .db import Case, Database
from .embed import EmbedConfigError, Embedder

logger = logging.getLogger(__name__)


class _VectorIndex:
    """One case's vectors as a normalized float32 matrix (rows = chunks)."""

    def __init__(self, chunk_ids: np.ndarray, matrix: np.ndarray):
        self.chunk_ids = chunk_ids
        self.matrix = matrix

    def topk(self, query: list[float], k: int) -> list[tuple[int, float]]:
        if not len(self.chunk_ids):
            return []
        q = np.asarray(query, dtype=np.float32)
        if q.shape[0] != self.matrix.shape[1]:
            raise EmbedConfigError(
                f"Query vector has {q.shape[0]} dims but the case index has {self.matrix.shape[1]}."
            )
        q /= float(np.linalg.norm(q)) or 1.0
        scores = self.matrix @ q
        k = min(k, len(scores))
        idx = np.argpartition(-scores, k - 1)[:k]
        idx = idx[np.argsort(-scores[idx])]
        return [(int(self.chunk_ids[i]), float(scores[i])) for i in idx]


# Cached per (database file, case, model). Rebuilt when the case's vectors change
# (count / newest chunk id), e.g. after an ingest in another process.
_INDEX_CACHE: "OrderedDict[tuple[str, int, str], tuple[Any, _VectorIndex]]" = OrderedDict()
_INDEX_LOCK = threading.Lock()
_INDEX_CACHE_MAX = 3


def _vector_index(db: Database, case: Case, model: str) -> _VectorIndex:
    sig = db.embedding_signature(case.id)
    count, _max_id, models = sig
    if count and model not in models:
        raise EmbedConfigError(
            f"Case {case.slug!r} was indexed with {', '.join(models)}, but the server is "
            f"embedding queries with {model}. Semantic search can't compare the two. Start the "
            "server with the same embedding settings used at ingest (usually: set VOYAGE_API_KEY), "
            "or re-ingest the case."
        )
    key = (str(db.path), case.id, model)
    with _INDEX_LOCK:
        hit = _INDEX_CACHE.get(key)
        if hit and hit[0] == sig:
            _INDEX_CACHE.move_to_end(key)
            return hit[1]
        rows = db.iter_embedding_vectors(case.id, model)
        ids = np.fromiter((int(r[0]) for r in rows), dtype=np.int64, count=len(rows))
        if rows:
            matrix = np.asarray([json.loads(bytes(r[1]).decode("utf-8")) for r in rows], dtype=np.float32)
            norms = np.linalg.norm(matrix, axis=1, keepdims=True)
            norms[norms == 0] = 1.0
            matrix /= norms
        else:
            matrix = np.zeros((0, 1), dtype=np.float32)
        index = _VectorIndex(ids, matrix)
        _INDEX_CACHE[key] = (sig, index)
        _INDEX_CACHE.move_to_end(key)
        while len(_INDEX_CACHE) > _INDEX_CACHE_MAX:
            _INDEX_CACHE.popitem(last=False)
        return index


def semantic_search(
    db: Database, embedder: Embedder, case: Case, query: str, k: int
) -> list[tuple[float, dict[str, Any]]]:
    index = _vector_index(db, case, embedder.model_id)
    if not len(index.chunk_ids):
        return []
    top = index.topk(embedder.embed_query(query), k)
    metas = db.chunk_hits([cid for cid, _ in top])
    return [(score, metas[cid]) for cid, score in top if cid in metas]

Mode = Literal["hybrid", "keyword", "semantic"]


def encode_rel_path(rel: str) -> str:
    return "/".join(quote(p, safe="") for p in rel.split("/") if p)


def file_urls(settings: Settings, case: Case, rel_path: str) -> dict[str, str]:
    enc = encode_rel_path(rel_path)
    raw = f"{settings.public_base.rstrip('/')}/files/{case.slug}/{enc}"
    return {
        "open_url": f"{settings.public_base.rstrip('/')}/view/{case.slug}/{enc}",
        "raw_url": raw,
        "download_url": f"{raw}?dl=1",
    }


def rrf_fuse(
    keyword_hits: list[dict[str, Any]],
    semantic_hits: list[tuple[float, dict[str, Any]]],
    k: int = 20,
    rrf_k: int = 60,
) -> list[dict[str, Any]]:
    scores: dict[int, float] = {}
    meta_by_id: dict[int, dict[str, Any]] = {}

    for rank, h in enumerate(keyword_hits):
        cid = int(h["chunk_id"])
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (rrf_k + rank + 1)
        meta_by_id[cid] = {
            "chunk_id": cid,
            "text": h["text"],
            "bates": h.get("bates") or h.get("file_bates"),
            "page_start": h.get("page_start"),
            "page_end": h.get("page_end"),
            "heading": h.get("heading"),
            "start_sec": h.get("start_sec"),
            "end_sec": h.get("end_sec"),
            "rel_path": h["rel_path"],
            "name": h["name"],
            "file_id": h["file_id"],
            "keyword_rank": rank + 1,
        }

    for rank, (score, meta) in enumerate(semantic_hits):
        cid = int(meta["chunk_id"])
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (rrf_k + rank + 1)
        base = meta_by_id.get(cid, {**meta, "chunk_id": cid})
        base["semantic_score"] = score
        base["semantic_rank"] = rank + 1
        meta_by_id[cid] = base

    ordered = sorted(scores.items(), key=lambda x: x[1], reverse=True)[:k]
    out = []
    for cid, fused in ordered:
        m = dict(meta_by_id[cid])
        m["score"] = fused
        out.append(m)
    return out


def search_case(
    db: Database,
    settings: Settings,
    embedder: Embedder,
    case: Case,
    query: str,
    *,
    mode: Mode = "hybrid",
    top_k: int = 12,
) -> list[dict[str, Any]]:
    query = (query or "").strip()
    if not query:
        return []

    keyword_hits: list[dict[str, Any]] = []
    semantic_hits: list[tuple[float, dict[str, Any]]] = []

    if mode in ("hybrid", "keyword"):
        try:
            keyword_hits = db.fts_search(case.id, query, limit=max(top_k * 3, 30))
        except Exception as e:
            logger.warning("keyword search failed: %s", e)
            keyword_hits = []

    if mode in ("hybrid", "semantic"):
        try:
            semantic_hits = semantic_search(db, embedder, case, query, k=max(top_k * 3, 30))
        except EmbedConfigError:
            # Misconfiguration: say so instead of quietly returning keyword-only results.
            raise
        except Exception as e:
            if mode == "semantic":
                raise
            # Hybrid: a transient embedding outage shouldn't hide keyword hits.
            logger.warning("semantic part of hybrid search failed: %s", e)
            semantic_hits = []

    if mode == "keyword":
        fused = [
            {
                "chunk_id": h["chunk_id"],
                "text": h["text"],
                "bates": h.get("bates") or h.get("file_bates"),
                "page_start": h.get("page_start"),
                "page_end": h.get("page_end"),
                "heading": h.get("heading"),
                "start_sec": h.get("start_sec"),
                "end_sec": h.get("end_sec"),
                "rel_path": h["rel_path"],
                "name": h["name"],
                "file_id": h["file_id"],
                "score": -float(h.get("score") or 0),
            }
            for h in keyword_hits[:top_k]
        ]
    elif mode == "semantic":
        fused = [
            {**meta, "score": score}
            for score, meta in semantic_hits[:top_k]
        ]
    else:
        fused = rrf_fuse(keyword_hits, semantic_hits, k=top_k)

    for hit in fused:
        hit.update(file_urls(settings, case, hit["rel_path"]))
        # Snippet
        text = hit.get("text") or ""
        hit["snippet"] = text[:500] + ("…" if len(text) > 500 else "")
    return fused
