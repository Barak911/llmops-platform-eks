"""The proxy authenticates to LiteLLM with its OWN key, never the client's (D1)."""

from __future__ import annotations

from semantic_cache_proxy.upstream import UpstreamClient


def test_bearer_auth_set_when_key_present() -> None:
    c = UpstreamClient("http://litellm:4000", 60.0, api_key="sk-secret")
    assert c._client.headers["authorization"] == "Bearer sk-secret"


def test_no_auth_header_when_key_absent() -> None:
    c = UpstreamClient("http://litellm:4000", 60.0)
    assert "authorization" not in c._client.headers
