"""Cache-key derivation — deterministic and tenant-aware."""

from __future__ import annotations

from semantic_cache_proxy.keys import parts_from_chat_request


def test_extracts_user_and_system_from_simple_chat() -> None:
    body = {
        "messages": [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "What is Kubernetes?"},
        ]
    }
    parts = parts_from_chat_request(body, tenant_id="alice")
    assert parts.tenant_id == "alice"
    assert parts.user_message == "What is Kubernetes?"
    assert len(parts.system_prompt_hash) == 16  # 16-hex prefix of sha256
    assert parts.redis_namespace.startswith("alice:")


def test_namespace_changes_with_system_prompt() -> None:
    """Different system prompts MUST produce different namespaces."""
    body_a = {
        "messages": [
            {"role": "system", "content": "You are a coding assistant."},
            {"role": "user", "content": "Hello"},
        ]
    }
    body_b = {
        "messages": [
            {"role": "system", "content": "You are a legal assistant."},
            {"role": "user", "content": "Hello"},
        ]
    }
    a = parts_from_chat_request(body_a, tenant_id="t1")
    b = parts_from_chat_request(body_b, tenant_id="t1")

    assert a.system_prompt_hash != b.system_prompt_hash
    assert a.redis_namespace != b.redis_namespace


def test_namespace_isolated_by_tenant() -> None:
    """Same system prompt + same user message under different tenants
    MUST produce different namespaces."""
    body = {
        "messages": [
            {"role": "system", "content": "You are helpful."},
            {"role": "user", "content": "Hi"},
        ]
    }
    alice = parts_from_chat_request(body, tenant_id="alice")
    bob = parts_from_chat_request(body, tenant_id="bob")

    # Same system prompt hash (deterministic)
    assert alice.system_prompt_hash == bob.system_prompt_hash
    # But the full namespace differs because tenant differs
    assert alice.redis_namespace != bob.redis_namespace


def test_assistant_messages_ignored_in_keys() -> None:
    """Conversation history (assistant messages) should not affect the cache key —
    otherwise every multi-turn conversation gets a unique key and we'd never hit."""
    body_short = {
        "messages": [
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": "What's 2+2?"},
        ]
    }
    body_with_history = {
        "messages": [
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Hi there!"},
            {"role": "user", "content": "What's 2+2?"},
        ]
    }
    short = parts_from_chat_request(body_short, tenant_id="t1")
    history = parts_from_chat_request(body_with_history, tenant_id="t1")

    # Same user message → same lookup vector (after embed); same namespace
    assert short.user_message == history.user_message
    assert short.system_prompt_hash == history.system_prompt_hash


def test_rejects_empty_messages() -> None:
    import pytest

    with pytest.raises(ValueError, match="no messages"):
        parts_from_chat_request({"messages": []}, tenant_id="x")


def test_rejects_missing_user_message() -> None:
    import pytest

    body = {"messages": [{"role": "system", "content": "Just a system prompt"}]}
    with pytest.raises(ValueError, match="no user message"):
        parts_from_chat_request(body, tenant_id="x")


def test_namespace_changes_with_model() -> None:
    """Same prompt, different model MUST produce different namespaces —
    otherwise one model's answer could be served for another."""
    base = {"messages": [{"role": "user", "content": "Hi"}]}
    a = parts_from_chat_request({**base, "model": "chat-default"}, tenant_id="t1")
    b = parts_from_chat_request({**base, "model": "claude-haiku"}, tenant_id="t1")
    assert a.system_prompt_hash != b.system_prompt_hash


def test_namespace_changes_with_sampling_params() -> None:
    """Different max_tokens / temperature MUST produce different namespaces."""
    base = {"messages": [{"role": "user", "content": "Hi"}], "model": "m"}
    a = parts_from_chat_request({**base, "max_tokens": 40}, tenant_id="t1")
    b = parts_from_chat_request({**base, "max_tokens": 2000}, tenant_id="t1")
    c = parts_from_chat_request({**base, "temperature": 0.0}, tenant_id="t1")
    d = parts_from_chat_request({**base, "temperature": 1.0}, tenant_id="t1")
    assert a.system_prompt_hash != b.system_prompt_hash
    assert c.system_prompt_hash != d.system_prompt_hash


def test_model_version_busts_namespace() -> None:
    """Bumping model_version MUST change the namespace — so a model upgrade under a
    stable name stops replaying stale answers instead of waiting for TTL."""
    body = {"messages": [{"role": "user", "content": "Hi"}], "model": "m"}
    v1 = parts_from_chat_request(body, tenant_id="t1", model_version="v1")
    v2 = parts_from_chat_request(body, tenant_id="t1", model_version="v2")
    assert v1.system_prompt_hash != v2.system_prompt_hash


def test_embedder_change_busts_namespace() -> None:
    """A different embedding model produces incomparable vectors; the namespace
    MUST change so old vectors are never matched against the new embedder."""
    body = {"messages": [{"role": "user", "content": "Hi"}], "model": "m"}
    a = parts_from_chat_request(body, tenant_id="t1", embedding_model="all-MiniLM-L6-v2")
    b = parts_from_chat_request(body, tenant_id="t1", embedding_model="bge-small-en")
    assert a.system_prompt_hash != b.system_prompt_hash
