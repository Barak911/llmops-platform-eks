"""Cacheability gate (A2), hit-response id regeneration (A5), and near-miss
similarity observation (A1)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest

from semantic_cache_proxy.cache import CacheHit, SemanticCache
from semantic_cache_proxy.keys import CacheKeyParts
from semantic_cache_proxy.main import _hit_response, _should_bypass
from semantic_cache_proxy.metrics import cache_similarity

# ---------- A2: cacheability gate ----------

@pytest.mark.parametrize(
    "body,expected",
    [
        ({}, False),                                   # no temp, no tools → cacheable
        ({"temperature": 0.0}, False),                 # deterministic → cacheable
        ({"temperature": 0.3}, False),                 # exactly at the ceiling → cacheable
        ({"temperature": 0.31}, True),                 # just above → bypass
        ({"temperature": 0.9}, True),                  # creative → bypass
        ({"tools": [{"type": "function"}]}, True),     # tool-calling → always bypass
        ({"tools": [], "temperature": 0.0}, False),    # empty tools list is falsy → cacheable
    ],
)
def test_should_bypass(body: dict, expected: bool) -> None:
    assert _should_bypass(body, max_temperature=0.3) is expected


# ---------- A5: hit response regenerates id ----------

def test_hit_response_regenerates_id_and_created() -> None:
    cached = {"id": "chatcmpl-ORIGINAL", "created": 1, "model": "m",
              "usage": {"completion_tokens": 5}, "choices": [{"message": {"content": "hi"}}]}
    hit = CacheHit(response_body=cached, similarity=0.97, cached_user_msg="hi")
    parts = CacheKeyParts(tenant_id="t1", system_prompt_hash="h", user_message="hi")

    resp = _hit_response(hit, tenant_present="yes", parts=parts)
    payload = json.loads(resp.body)

    assert resp.headers["X-Cache"] == "HIT"
    assert payload["id"] != "chatcmpl-ORIGINAL"      # collision-safe fresh id
    assert payload["id"].startswith("chatcmpl-")
    assert payload["created"] != 1                    # refreshed timestamp
    assert payload["choices"] == cached["choices"]    # content preserved
    # The cached dict itself must not be mutated (lookup returns a fresh copy,
    # but _hit_response also shallow-copies before mutating).
    assert cached["id"] == "chatcmpl-ORIGINAL"


# ---------- A1: similarity observed on every candidate (hit AND near-miss) ----------

@dataclass
class _FakeDoc:
    response_json: str
    user_msg: str
    dist: str


def _result(doc: _FakeDoc | None) -> MagicMock:
    res = MagicMock()
    res.total = 0 if doc is None else 1
    res.docs = [] if doc is None else [doc]
    return res


def _hist_count() -> float:
    for metric in cache_similarity.collect():
        for s in metric.samples:
            if s.name.endswith("_count"):
                return s.value
    return 0.0


def _cache() -> tuple[SemanticCache, MagicMock]:
    client = MagicMock()
    ft = MagicMock()
    ft.search = AsyncMock()
    client.ft = MagicMock(return_value=ft)
    cache = SemanticCache(
        client=client, index_name="t", key_prefix="cache:",
        embedding_dim=4, similarity_threshold=0.92, ttl_seconds=3600,
    )
    return cache, client


async def test_near_miss_is_observed() -> None:
    """A below-threshold nearest neighbour returns None but STILL records its
    similarity — that near-miss distribution is what you tune the threshold on."""
    cache, client = _cache()
    client.ft.return_value.search.return_value = _result(
        _FakeDoc(response_json=json.dumps({"id": "x"}), user_msg="x", dist="0.5")  # sim 0.5
    )
    before = _hist_count()
    emb = np.array([1, 0, 0, 0], dtype=np.float32)
    hit = await cache.lookup(tenant="t1", sys_hash="h", embedding=emb)
    assert hit is None                       # below threshold → miss
    assert _hist_count() == before + 1       # ...but observed anyway


async def test_empty_namespace_is_not_observed() -> None:
    """No candidate at all → nothing to observe (don't pollute the histogram)."""
    cache, client = _cache()
    client.ft.return_value.search.return_value = _result(None)
    before = _hist_count()
    emb = np.array([1, 0, 0, 0], dtype=np.float32)
    hit = await cache.lookup(tenant="t1", sys_hash="h", embedding=emb)
    assert hit is None
    assert _hist_count() == before           # unchanged
