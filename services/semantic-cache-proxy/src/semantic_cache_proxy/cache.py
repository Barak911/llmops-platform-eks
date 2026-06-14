"""Redis Stack vector-cache backend.

Wraps RediSearch HNSW operations into a friendly interface. The index
schema:

    FT.CREATE semantic-cache ON HASH PREFIX 1 cache:
        SCHEMA
            tenant         TAG
            scope_hash       TAG
            response_json  TEXT NOINDEX                 (the cached body)
            user_msg       TEXT NOINDEX                 (for debugging only)
            embedding      VECTOR HNSW 6 TYPE FLOAT32
                                    DIM <embedding_dim>
                                    DISTANCE_METRIC COSINE

Lookup is two-phase:
  1. Pre-filter by exact tag match on (tenant, scope_hash) — fast
  2. Within the filtered set, KNN-1 the embedding by cosine distance

Cache hit when min_distance <= (1 - similarity_threshold). Because we
L2-normalize vectors, cosine_distance = 1 - cosine_similarity exactly.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any

import numpy as np
import redis.asyncio as redis
from redis.commands.search.field import TagField, TextField, VectorField
from redis.commands.search.index_definition import IndexDefinition, IndexType
from redis.commands.search.query import Query

from .metrics import cache_similarity

logger = logging.getLogger(__name__)


@dataclass
class CacheHit:
    """A successful cache lookup."""

    response_body: dict[str, Any]
    similarity: float
    cached_user_msg: str  # the message that was actually cached (for debug)


class SemanticCache:
    """Async-only Redis Stack vector cache.

    One instance per proxy process. Shares a connection pool internally.
    """

    def __init__(
        self,
        client: redis.Redis,
        *,
        index_name: str,
        key_prefix: str,
        embedding_dim: int,
        similarity_threshold: float,
        ttl_seconds: int,
    ) -> None:
        self._r = client
        self._index_name = index_name
        self._key_prefix = key_prefix
        self._embedding_dim = embedding_dim
        # Convert similarity threshold to a max acceptable distance.
        self._max_distance = 1.0 - similarity_threshold
        self._ttl = ttl_seconds

    async def ensure_index(self) -> None:
        """Create the HNSW index if it doesn't already exist. Idempotent."""
        try:
            info = await self._r.ft(self._index_name).info()
            logger.info("redis index '%s' already exists (%s docs)", self._index_name, info["num_docs"])
            return
        except redis.ResponseError:
            pass  # index doesn't exist; create it below

        schema = (
            TagField("tenant"),
            TagField("scope_hash"),
            # Stored-but-not-searched fields. RediSearch requires a NOINDEX field
            # to also be SORTABLE, otherwise it rejects the schema ("Non-Sortable
            # non-Indexable fields are ignored"). SORTABLE just keeps the value
            # returnable from search results; we never sort on it.
            TextField("response_json", no_index=True, sortable=True),
            TextField("user_msg", no_index=True, sortable=True),
            VectorField(
                "embedding",
                "HNSW",
                {
                    "TYPE": "FLOAT32",
                    "DIM": self._embedding_dim,
                    "DISTANCE_METRIC": "COSINE",
                    "M": 16,
                    "EF_CONSTRUCTION": 200,
                },
            ),
        )
        definition = IndexDefinition(
            prefix=[self._key_prefix],
            index_type=IndexType.HASH,
        )
        await self._r.ft(self._index_name).create_index(schema, definition=definition)
        logger.info("created redis index '%s' with HNSW vector field", self._index_name)

    async def lookup(
        self,
        *,
        tenant: str,
        scope_hash: str,
        embedding: np.ndarray,
    ) -> CacheHit | None:
        """KNN-1 search within (tenant, scope_hash) namespace.

        Returns CacheHit if best match's similarity >= threshold, else None.
        """
        # RediSearch syntax: tag filters + KNN are combined in one query
        query = (
            Query(f"(@tenant:{{{tenant}}} @scope_hash:{{{scope_hash}}})=>[KNN 1 @embedding $vec AS dist]")
            .return_fields("response_json", "user_msg", "dist")
            .dialect(2)
        )
        params = {"vec": embedding.astype(np.float32).tobytes()}

        try:
            res = await self._r.ft(self._index_name).search(query, query_params=params)
        except redis.ResponseError as e:
            logger.warning("redis search error: %s", e)
            return None

        if res.total == 0 or not res.docs:
            return None

        top = res.docs[0]
        distance = float(top.dist)
        similarity = 1.0 - distance

        # Observe the best-match similarity on EVERY lookup that found a
        # candidate — hits AND near-misses. The near-miss distribution is the
        # signal you tune the threshold on ("my hits cluster at 0.95, I could
        # loosen to 0.90"); observing only hits hides exactly that.
        cache_similarity.observe(similarity)

        if distance > self._max_distance:
            return None  # closest match still too far

        return CacheHit(
            response_body=json.loads(top.response_json),
            similarity=similarity,
            cached_user_msg=top.user_msg,
        )

    async def store(
        self,
        *,
        tenant: str,
        scope_hash: str,
        user_msg: str,
        embedding: np.ndarray,
        response_body: dict[str, Any],
    ) -> str:
        """Store a new cache entry. Returns the Redis key used."""
        cache_key = f"{self._key_prefix}{uuid.uuid4().hex}"
        await self._r.hset(
            cache_key,
            mapping={
                "tenant": tenant,
                "scope_hash": scope_hash,
                "user_msg": user_msg,
                "response_json": json.dumps(response_body),
                "embedding": embedding.astype(np.float32).tobytes(),
            },
        )
        if self._ttl > 0:
            await self._r.expire(cache_key, self._ttl)
        return cache_key
