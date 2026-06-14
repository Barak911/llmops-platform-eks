"""The security contract test.

Proves the proxy NEVER returns one tenant's cached response to another tenant —
even for identical prompts under identical system instructions.

If this test ever fails, the proxy has a multi-tenant data leak.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest

from semantic_cache_proxy.cache import CacheHit, SemanticCache


@dataclass
class _FakeDoc:
    """Mimics a redis-py search.Document with the fields we use."""

    response_json: str
    user_msg: str
    dist: str  # redis returns numeric fields as strings


def _fake_search_result(doc: _FakeDoc | None) -> MagicMock:
    res = MagicMock()
    if doc is None:
        res.total = 0
        res.docs = []
    else:
        res.total = 1
        res.docs = [doc]
    return res


@pytest.fixture
def fake_redis_client() -> MagicMock:
    """A redis client where the FT(...).search() call is fully controllable per test."""
    client = MagicMock()
    ft = MagicMock()
    ft.search = AsyncMock()
    client.ft = MagicMock(return_value=ft)
    return client


@pytest.fixture
def cache(fake_redis_client: MagicMock) -> SemanticCache:
    return SemanticCache(
        client=fake_redis_client,
        index_name="test-index",
        key_prefix="cache:",
        embedding_dim=4,
        similarity_threshold=0.92,
        ttl_seconds=3600,
    )


def _alice_response() -> dict[str, Any]:
    """A response that ONLY Alice should ever see."""
    return {
        "id": "chatcmpl-alice-only",
        "model": "test",
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "CONFIDENTIAL: Q3 revenue is $42M",
                }
            }
        ],
        "usage": {"completion_tokens": 8},
    }


async def test_alice_query_returns_alice_cache(
    cache: SemanticCache, fake_redis_client: MagicMock
) -> None:
    """Sanity: when Alice queries her own cache, she gets her response."""
    fake_redis_client.ft.return_value.search.return_value = _fake_search_result(
        _FakeDoc(
            response_json=json.dumps(_alice_response()),
            user_msg="What is the Q3 revenue?",
            dist="0.02",  # distance 0.02 → similarity 0.98 → hit
        )
    )

    hit = await cache.lookup(
        tenant="alice",
        scope_hash="abc123",
        embedding=np.array([0.5, 0.5, 0.5, 0.5], dtype=np.float32),
    )

    assert hit is not None
    assert hit.similarity == pytest.approx(0.98)
    assert hit.response_body["choices"][0]["message"]["content"].startswith("CONFIDENTIAL")

    # And the redis call was correctly scoped by tenant tag
    call_args = fake_redis_client.ft.return_value.search.call_args
    query_obj = call_args.args[0]
    # The Query body should reference alice's tenant tag
    assert "alice" in str(query_obj._query_string)  # noqa: SLF001


async def test_bob_query_with_no_match_in_his_namespace_returns_miss(
    cache: SemanticCache, fake_redis_client: MagicMock
) -> None:
    """The core contract: even if Alice has a similar cached entry, Bob's
    lookup is scoped to Bob's tenant tag. Bob gets a miss.

    We model this by saying Bob's tenant-scoped search returns 0 results —
    exactly what RediSearch returns when the tenant tag filter eliminates
    Alice's entries.
    """
    fake_redis_client.ft.return_value.search.return_value = _fake_search_result(None)

    hit = await cache.lookup(
        tenant="bob",
        scope_hash="abc123",  # same system prompt as Alice's
        embedding=np.array([0.5, 0.5, 0.5, 0.5], dtype=np.float32),  # same embedding
    )

    assert hit is None

    # Verify the search was scoped to Bob, not Alice
    query_obj = fake_redis_client.ft.return_value.search.call_args.args[0]
    assert "bob" in str(query_obj._query_string)  # noqa: SLF001
    assert "alice" not in str(query_obj._query_string)  # noqa: SLF001


async def test_above_threshold_distance_is_not_a_hit(
    cache: SemanticCache, fake_redis_client: MagicMock
) -> None:
    """Even within a tenant's namespace, a too-distant match must not be returned.

    Threshold 0.92 → max distance 0.08. Distance 0.20 must miss.
    """
    fake_redis_client.ft.return_value.search.return_value = _fake_search_result(
        _FakeDoc(
            response_json=json.dumps({"id": "x", "choices": []}),
            user_msg="some unrelated msg",
            dist="0.20",  # similarity 0.80, below 0.92 threshold
        )
    )

    hit = await cache.lookup(
        tenant="alice",
        scope_hash="abc",
        embedding=np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32),
    )
    assert hit is None


async def test_scope_hash_isolates_within_tenant(
    cache: SemanticCache, fake_redis_client: MagicMock
) -> None:
    """Even one tenant with two different system prompts MUST get separated caches.

    This is the per-system-prompt scoping (decision 4C). Asked Alice's
    'legal assistant' a question? Don't return that answer to Alice's
    'coding assistant' even though it's the same tenant.

    We model this the same way as the cross-tenant case: a different scope_hash
    in the query string means the prefilter narrows differently.
    """
    fake_redis_client.ft.return_value.search.return_value = _fake_search_result(None)

    hit = await cache.lookup(
        tenant="alice",
        scope_hash="coding_hash",  # different from where the response was stored
        embedding=np.array([0.5, 0.5, 0.5, 0.5], dtype=np.float32),
    )

    assert hit is None
    query_obj = fake_redis_client.ft.return_value.search.call_args.args[0]
    assert "coding_hash" in str(query_obj._query_string)  # noqa: SLF001
