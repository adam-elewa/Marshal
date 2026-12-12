from __future__ import annotations

import hashlib
import os
import struct
from typing import Sequence

import numpy as np

from .config import Settings


class EmbedConfigError(RuntimeError):
    """Embedding backend is misconfigured (missing key, or index built with another model)."""


class Embedder:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.backend = settings.embed_backend
        self.model = settings.embed_model
        self._voyage = None
        if self.backend not in ("voyage", "hash"):
            raise EmbedConfigError(
                f"MARSHAL_EMBED_BACKEND={self.backend!r} is not supported (use voyage or hash)."
            )
        key = settings.voyage_api_key or os.environ.get("VOYAGE_API_KEY")
        if self.backend == "voyage":
            if not key:
                # Never fall back silently: vectors from the two backends don't mix, so a
                # server started without the key would quietly lose semantic search.
                raise EmbedConfigError(
                    "VOYAGE_API_KEY is not set, so Marshal can't embed text for semantic search. "
                    "Set VOYAGE_API_KEY (or MARSHAL_VOYAGE_API_KEY, or add it to ~/.marshal/env.sh). "
                    "To run without Voyage, set MARSHAL_EMBED_BACKEND=hash — a weak local "
                    "fallback for testing; cases must then be ingested with the same setting."
                )
            import voyageai

            self._voyage = voyageai.Client(api_key=key)

    @property
    def model_id(self) -> str:
        return self.model if self.backend == "voyage" else "hash-384"

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        if self.backend == "voyage" and self._voyage is not None:
            # Voyage batch limit ~128
            out: list[list[float]] = []
            batch_size = 64
            for i in range(0, len(texts), batch_size):
                batch = list(texts[i : i + batch_size])
                resp = self._voyage.embed(batch, model=self.model, input_type="document")
                out.extend([list(v) for v in resp.embeddings])
            return out
        return [self._hash_embed(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        if self.backend == "voyage" and self._voyage is not None:
            resp = self._voyage.embed([text], model=self.model, input_type="query")
            return list(resp.embeddings[0])
        return self._hash_embed(text)

    def _hash_embed(self, text: str, dim: int = 384) -> list[float]:
        """Deterministic bag-of-hashes embedding for offline / no-key mode."""
        vec = np.zeros(dim, dtype=np.float32)
        for tok in text.lower().split():
            h = hashlib.sha256(tok.encode("utf-8")).digest()
            idx = struct.unpack_from(">I", h, 0)[0] % dim
            sign = 1.0 if h[4] % 2 == 0 else -1.0
            vec[idx] += sign
        n = float(np.linalg.norm(vec))
        if n > 0:
            vec /= n
        return vec.tolist()

