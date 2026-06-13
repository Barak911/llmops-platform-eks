"""Cache-key construction.

Implements the three-level scoping we picked (decision 4C):
    key_namespace = (tenant_id, sha256(system_prompt))
    similarity within namespace = embed(user_msg)

This file's job is to extract the (tenant_id, system_prompt, user_msg) tuple
from an OpenAI ChatCompletion request body. Nothing here actually touches
Redis or embeddings — separation of concerns keeps testing clean.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CacheKeyParts:
    """The semantic parts of a cache key, derived from a request.

    Used to form Redis key prefixes (for exact-match lookup) and the
    embedding text (for similarity search within that prefix).
    """

    tenant_id: str
    system_prompt_hash: str  # 16-hex-char SHA-256 prefix; enough for collision safety
    user_message: str  # the text we embed

    @property
    def redis_namespace(self) -> str:
        """Redis key prefix scoping this entry's namespace."""
        return f"{self.tenant_id}:{self.system_prompt_hash}"


def parts_from_chat_request(
    body: dict[str, Any],
    tenant_id: str,
    *,
    embedding_model: str = "",
    model_version: str = "",
) -> CacheKeyParts:
    """Extract cache-key parts from a chat completion request.

    Behavior:
      - The last 'user' message is what gets embedded.
      - All 'system' messages (concatenated, in order) form the system_prompt.
      - 'assistant' messages are IGNORED for cache-key purposes — they're
        prior model output, not new input.

    Why ignore assistant messages: if we included them, every conversation
    turn would have a unique key and we'd never hit. Treating the system
    prompt as the namespace and the latest user message as the query is the
    pattern most production caches use.

    `embedding_model` and `model_version` are folded into the namespace so that
    swapping the embedder (vectors become incomparable) or upgrading the served
    model under a stable name busts the cache instead of replaying stale answers.
    """
    messages = body.get("messages", [])
    if not messages:
        raise ValueError("request has no messages")

    system_parts: list[str] = []
    user_message: str | None = None

    for msg in messages:
        role = msg.get("role")
        content = msg.get("content", "")
        if not isinstance(content, str):
            # OpenAI vision-style content arrays; serialize for hashing/embedding.
            content = str(content)

        if role == "system":
            system_parts.append(content)
        elif role == "user":
            user_message = content

    if user_message is None:
        raise ValueError("no user message in request")

    system_prompt = "\n".join(system_parts)

    # The scope hash namespaces the cache. It MUST include the model and sampling
    # parameters that change the answer, not just the system prompt — otherwise a
    # `model: claude-haiku` request could be served a cached Llama response, or a
    # `max_tokens: 2000` request a 40-token cached answer.
    scope = json.dumps(
        {
            "system": system_prompt,
            "model": body.get("model", ""),
            "model_version": model_version,
            "embedding_model": embedding_model,
            "temperature": body.get("temperature"),
            "top_p": body.get("top_p"),
            "max_tokens": body.get("max_tokens"),
            "tools": bool(body.get("tools")),
        },
        sort_keys=True,
        default=str,
    )
    scope_hash = hashlib.sha256(scope.encode("utf-8")).hexdigest()[:16]

    return CacheKeyParts(
        tenant_id=tenant_id,
        system_prompt_hash=scope_hash,
        user_message=user_message,
    )
