"""Cache hit/miss roundtrip — store an entry, look it up by similar embedding."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest

from semantic_cache_proxy.cache import SemanticCache


@dataclass
class _FakeDoc:
    response_json: str
    user_msg: str
    dist: str


def _fake_result(doc: _FakeDoc | None) -> MagicMock:
    res = MagicMock()
    if doc is None:
        res.total = 0
        res.docs = []
    else:
        res.total = 1
        res.docs = [doc]
    return res


@pytest.fixture
def cache_with_mock_redis() -> tuple[SemanticCache, MagicMock]:
    client = MagicMock()
    ft = MagicMock()
    ft.search = AsyncMock()
    client.ft = MagicMock(return_value=ft)
    client.hset = AsyncMock(return_value=1)
    client.expire = AsyncMock(return_value=True)

    cache = SemanticCache(
        client=client,
        index_name="test",
        key_prefix="cache:",
        embedding_dim=4,
        similarity_threshold=0.92,
        ttl_seconds=3600,
    )
    return cache, client


async def test_store_writes_hash_with_ttl(
    cache_with_mock_redis: tuple[SemanticCache, MagicMock],
) -> None:
    cache, client = cache_with_mock_redis
    body: dict[str, Any] = {"id": "x", "choices": [{"message": {"content": "ok"}}]}

    key = await cache.store(
        tenant="t1",
        scope_hash="hash1",
        user_msg="hello",
        embedding=np.array([1, 0, 0, 0], dtype=np.float32),
        response_body=body,
    )

    # Wrote a hash and set TTL
    assert key.startswith("cache:")
    client.hset.assert_awaited_once()
    client.expire.assert_awaited_once()

    # Verify the stored fields include serialized response + tenant scoping
    mapping = client.hset.await_args.kwargs["mapping"]
    assert mapping["tenant"] == "t1"
    assert mapping["scope_hash"] == "hash1"
    assert json.loads(mapping["response_json"])["id"] == "x"


async def test_lookup_hit_returns_decoded_body(
    cache_with_mock_redis: tuple[SemanticCache, MagicMock],
) -> None:
    cache, client = cache_with_mock_redis
    stored_body = {"id": "y", "model": "test", "usage": {"completion_tokens": 7}}
    client.ft.return_value.search.return_value = _fake_result(
        _FakeDoc(
            response_json=json.dumps(stored_body),
            user_msg="msg",
            dist="0.05",  # similarity 0.95 — well above threshold 0.92
        )
    )

    hit = await cache.lookup(
        tenant="t1",
        scope_hash="hash1",
        embedding=np.array([1, 0, 0, 0], dtype=np.float32),
    )

    assert hit is not None
    assert hit.similarity == pytest.approx(0.95)
    assert hit.response_body == stored_body


async def test_lookup_miss_when_nothing_in_namespace(
    cache_with_mock_redis: tuple[SemanticCache, MagicMock],
) -> None:
    cache, client = cache_with_mock_redis
    client.ft.return_value.search.return_value = _fake_result(None)

    hit = await cache.lookup(
        tenant="t1",
        scope_hash="hash1",
        embedding=np.array([1, 0, 0, 0], dtype=np.float32),
    )
    assert hit is None


async def test_lookup_miss_when_best_match_below_threshold(
    cache_with_mock_redis: tuple[SemanticCache, MagicMock],
) -> None:
    cache, client = cache_with_mock_redis
    client.ft.return_value.search.return_value = _fake_result(
        _FakeDoc(
            response_json=json.dumps({"id": "x"}),
            user_msg="x",
            dist="0.5",  # similarity 0.5 — way below threshold
        )
    )

    hit = await cache.lookup(
        tenant="t1",
        scope_hash="hash1",
        embedding=np.array([1, 0, 0, 0], dtype=np.float32),
    )
    assert hit is None
