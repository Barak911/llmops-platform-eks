"""Forwarder to LiteLLM for cache misses."""

from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class UpstreamClient:
    """Thin async HTTP client to the LiteLLM gateway."""

    def __init__(self, base_url: str, timeout_seconds: float, api_key: str = "") -> None:
        # Authenticate to LiteLLM with the proxy's OWN key (set as a default
        # header on every request), not whatever the client sent. If LiteLLM has
        # a master_key, an unauthenticated call gets 401 — so a compromised pod
        # can't reach LiteLLM and spend the provider keys.
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(timeout_seconds),
            headers=headers,
        )

    async def chat_completions(
        self,
        body: dict[str, Any],
        *,
        forward_headers: dict[str, str],
    ) -> dict[str, Any]:
        """POST /v1/chat/completions and return the parsed response body.

        Streaming is intentionally NOT supported in this version — caching
        streamed responses requires buffering the entire stream server-side,
        which complicates the proxy. Future work.
        """
        resp = await self._client.post(
            "/v1/chat/completions",
            json=body,
            headers=forward_headers,
        )
        resp.raise_for_status()
        return resp.json()

    async def list_models(self) -> dict[str, Any]:
        """Passthrough /v1/models to LiteLLM. Always uncached."""
        resp = await self._client.get("/v1/models")
        resp.raise_for_status()
        return resp.json()

    async def close(self) -> None:
        await self._client.aclose()
