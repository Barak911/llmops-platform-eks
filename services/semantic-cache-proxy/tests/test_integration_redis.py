"""Integration test against a REAL Redis Stack.

The other tests mock Redis, so they can't catch schema/query bugs that only
surface against the real RediSearch module — e.g. a NOINDEX field that isn't
SORTABLE is rejected at index creation. This test spins up an actual
redis-stack-server container and exercises ensure_index → store → lookup,
including tenant isolation against a real index.

Skips automatically when Docker / testcontainers aren't available (so the unit
suite stays fast and dependency-free); CI runs it with Docker present.
"""

from __future__ import annotations

import asyncio

import numpy as np
import pytest

testcontainers = pytest.importorskip("testcontainers.core.container")
from testcontainers.core.container import DockerContainer  # noqa: E402
from testcontainers.core.waiting_utils import wait_for_logs  # noqa: E402

import redis.asyncio as redis  # noqa: E402

from semantic_cache_proxy.cache import SemanticCache  # noqa: E402

pytestmark = pytest.mark.integration

DIM = 8


def _vec(seed: float) -> np.ndarray:
    v = np.full(DIM, seed, dtype=np.float32)
    return v / np.linalg.norm(v)


async def _lookup_eventually(cache, **kw):
    """RediSearch indexes new hashes asynchronously; poll briefly for the doc.

    (In the live proxy there's always an upstream round-trip between store and the
    next lookup, so this lag is invisible there.)"""
    for _ in range(20):
        hit = await cache.lookup(**kw)
        if hit is not None:
            return hit
        await asyncio.sleep(0.2)
    return None


@pytest.fixture(scope="module")
def redis_url():
    try:
        container = DockerContainer("redis/redis-stack-server:7.4.0-v3").with_exposed_ports(6379)
        container.start()
    except Exception as e:  # Docker not available
        pytest.skip(f"Docker/redis-stack unavailable: {e}")
    try:
        wait_for_logs(container, "Ready to accept connections", timeout=60)
        host = container.get_container_host_ip()
        port = container.get_exposed_port(6379)
        yield f"redis://{host}:{port}"
    finally:
        container.stop()


@pytest.fixture
async def cache(redis_url):
    client = redis.from_url(redis_url, decode_responses=False, protocol=2)
    c = SemanticCache(
        client,
        index_name="it-index",
        key_prefix="it:",
        embedding_dim=DIM,
        similarity_threshold=0.92,
        ttl_seconds=3600,
    )
    await c.ensure_index()  # the call that fails on the NOINDEX/SORTABLE bug
    yield c
    await client.flushall()
    await client.aclose()


@pytest.mark.asyncio
async def test_ensure_index_store_and_hit(cache):
    emb = _vec(1.0)
    await cache.store(
        tenant="alice", scope_hash="s1", user_msg="hello",
        embedding=emb, response_body={"choices": [{"message": {"content": "hi"}}]},
    )
    hit = await _lookup_eventually(cache, tenant="alice", scope_hash="s1", embedding=emb)
    assert hit is not None
    assert hit.response_body["choices"][0]["message"]["content"] == "hi"


@pytest.mark.asyncio
async def test_real_tenant_isolation(cache):
    emb = _vec(1.0)
    await cache.store(
        tenant="alice", scope_hash="s1", user_msg="secret",
        embedding=emb, response_body={"x": "alice-only"},
    )
    # Confirm it's actually indexed for alice first (avoid a false pass from lag).
    assert await _lookup_eventually(cache, tenant="alice", scope_hash="s1", embedding=emb) is not None
    # Same vector, different tenant → must miss against the real index.
    assert await cache.lookup(tenant="bob", scope_hash="s1", embedding=emb) is None
