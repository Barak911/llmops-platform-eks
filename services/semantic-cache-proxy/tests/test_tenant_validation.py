"""Adversarial tenant-id validation tests.

The tenant id is interpolated into the RediSearch TAG filter
(`@tenant:{<value>}`), whose query syntax supports wildcards (*),
alternation (|), and braces. An unvalidated value like "ali*" or
"alice|bob" could therefore match OTHER tenants' cache entries —
turning the isolation feature into a cross-tenant read primitive.

These tests prove the proxy rejects any tenant id outside the safe
charset before it can reach the query layer.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from semantic_cache_proxy.main import TENANT_ID_RE, app

# TestClient used without a context manager does not run the lifespan,
# which is exactly what we want: the tenant gate fires before any
# app.state (embedder / redis / upstream) is touched.
client = TestClient(app)

CHAT_BODY = {
    "model": "chat-default",
    "messages": [{"role": "user", "content": "hello"}],
}

ADVERSARIAL_TENANTS = [
    "ali*",            # TAG prefix wildcard — would match alice, alibaba, ...
    "alice|bob",       # TAG alternation — would match either tenant
    "alice}",          # closes the TAG brace, breaks out of the filter
    "{alice",          # opens a brace
    "alice bob",       # whitespace splits the query expression
    "alice%20",        # encoded-space smuggling
    "a" * 65,          # over the length cap
    "",                # empty after strip
    "אליס",            # non-ASCII
    "alice\n",         # trailing control character
    "*",               # match-everything wildcard
]

VALID_TENANTS = ["alice", "bob-2", "tenant_42", "A" * 64]


@pytest.mark.parametrize("tenant", ADVERSARIAL_TENANTS)
def test_regex_rejects_adversarial_tenants(tenant: str) -> None:
    assert TENANT_ID_RE.fullmatch(tenant) is None


@pytest.mark.parametrize("tenant", VALID_TENANTS)
def test_regex_accepts_valid_tenants(tenant: str) -> None:
    assert TENANT_ID_RE.fullmatch(tenant) is not None


@pytest.mark.parametrize("tenant", ["ali*", "alice|bob", "alice}", "*"])
def test_endpoint_rejects_adversarial_tenant_with_400(tenant: str) -> None:
    resp = client.post(
        "/v1/chat/completions",
        json=CHAT_BODY,
        headers={"X-Tenant-Id": tenant},
    )
    assert resp.status_code == 400
    assert "X-Tenant-Id" in resp.json()["detail"]


def test_endpoint_rejects_missing_tenant_with_400() -> None:
    resp = client.post("/v1/chat/completions", json=CHAT_BODY)
    assert resp.status_code == 400
