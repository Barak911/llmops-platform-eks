"""Sentence-transformers embedding wrapper.

Loads the model once at process startup, runs on CPU. Embedding latency is
~5 ms on a t3.medium for the default all-MiniLM-L6-v2 model — fast enough
that the cache lookup remains hundreds of times cheaper than an LLM call.
"""

from __future__ import annotations

import logging

import numpy as np
from sentence_transformers import SentenceTransformer

logger = logging.getLogger(__name__)


class Embedder:
    """Single-model encoder. encode() is synchronous CPU work, called off the
    event loop via run_in_executor (see main.py); the model is loaded once and
    its forward pass is safe to invoke from multiple threads."""

    def __init__(self, model_name: str, expected_dim: int) -> None:
        logger.info("loading embedding model %s", model_name)
        self._model = SentenceTransformer(model_name, device="cpu")
        actual_dim = self._model.get_sentence_embedding_dimension()
        if actual_dim != expected_dim:
            raise ValueError(
                f"embedding_dim={expected_dim} does not match model output dim={actual_dim}. "
                f"Fix config to reflect reality."
            )
        self._dim = actual_dim
        logger.info("embedding model loaded, dim=%d", self._dim)

    @property
    def dim(self) -> int:
        return self._dim

    def encode(self, text: str) -> np.ndarray:
        """Encode a single string. Returns float32 numpy array, L2-normalized.

        L2 normalization is critical: cosine similarity between two
        L2-normalized vectors equals their dot product, which Redis's HNSW
        index computes natively for COSINE distance.
        """
        vec = self._model.encode(
            text,
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=False,
        )
        return vec.astype(np.float32)
