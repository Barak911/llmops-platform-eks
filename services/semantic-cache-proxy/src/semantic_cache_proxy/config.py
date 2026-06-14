"""Environment-driven configuration."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All proxy configuration. Reads from env vars (PROXY_<NAME>) or .env."""

    model_config = SettingsConfigDict(
        env_prefix="PROXY_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Upstream ---
    upstream_url: str = Field(
        default="http://litellm.llm.svc.cluster.local:4000",
        description="LiteLLM gateway base URL. Cache misses are forwarded here.",
    )
    upstream_timeout_seconds: float = Field(
        default=60.0,
        description="HTTP timeout for forwarding misses to LiteLLM.",
    )
    upstream_api_key: str = Field(
        default="",
        description=(
            "Bearer token the proxy presents to LiteLLM. When LiteLLM has a "
            "master_key set, this must match it. The proxy authenticates with its "
            "OWN key rather than forwarding the client's — so a compromised client "
            "can't reach LiteLLM (and the paid providers) directly. Empty = send no "
            "auth (only valid when LiteLLM has no master_key, e.g. local dev)."
        ),
    )

    # --- Embedding model ---
    embedding_model: str = Field(
        default="sentence-transformers/all-MiniLM-L6-v2",
        description="HuggingFace model ID for the embedding encoder. Loaded once at startup.",
    )
    embedding_dim: int = Field(
        default=384,
        description="Vector dimensionality. Must match embedding_model output.",
    )

    # --- Redis Stack ---
    redis_url: str = Field(
        default="redis://localhost:6379",
        description="Redis Stack URL (must have RediSearch module loaded).",
    )
    redis_index_name: str = Field(
        default="semantic-cache",
        description="RediSearch index name. One per proxy instance.",
    )
    redis_key_prefix: str = Field(
        default="cache:",
        description="Key prefix for all cache entries in Redis.",
    )

    # --- Cache behavior ---
    similarity_threshold: float = Field(
        default=0.92,
        ge=0.0,
        le=1.0,
        description="Cosine similarity above this = cache hit. 0.92 = strict-ish.",
    )
    ttl_seconds: int = Field(
        default=3600,
        description="TTL on each cached entry. 0 = no expiry.",
    )
    cache_max_temperature: float = Field(
        default=0.3,
        ge=0.0,
        description=(
            "Requests with temperature above this bypass the cache entirely "
            "(no lookup, no store). Replaying one sampled answer for a near-"
            "duplicate creative prompt is wrong; deterministic-ish requests "
            "(temp <= this) are safe to cache. tool-bearing requests always bypass."
        ),
    )
    model_version: str = Field(
        default="v1",
        description=(
            "Opaque version tag folded into the cache-key namespace alongside the "
            "embedding model. Bump it when the served model's weights change under a "
            "stable name (or the embedder changes) so old entries stop matching "
            "instead of replaying stale answers until TTL."
        ),
    )
    single_flight: bool = Field(
        default=True,
        description=(
            "Coalesce concurrent identical cache misses: only the first computes "
            "and stores; the rest await it and re-check the cache. NOTE: this is "
            "IN-PROCESS (per pod) — with N replicas, up to N upstream calls can "
            "still race on the same miss. It collapses the within-pod stampede, not "
            "the cross-replica one; a distributed Redis lock would be needed for that."
        ),
    )
    require_tenant_header: bool = Field(
        default=True,
        description=(
            "If True, requests without X-Tenant-Id are rejected with 400 (the safe "
            "default). If False, unscoped requests share a single `default` tenant "
            "namespace — convenient for local dev, but every caller then reads and "
            "writes the same cache, so only disable it in trusted single-tenant use."
        ),
    )

    # --- Observability ---
    otel_exporter_otlp_endpoint: str = Field(
        default="",
        description=(
            "OTLP endpoint for traces. Empty disables OTel export "
            "(useful for local dev; mandatory in prod)."
        ),
        alias="OTEL_EXPORTER_OTLP_ENDPOINT",
    )
    otel_service_name: str = Field(
        default="semantic-cache-proxy",
        alias="OTEL_SERVICE_NAME",
    )

    # --- Server ---
    host: str = Field(default="0.0.0.0", description="Bind host.")  # noqa: S104
    port: int = Field(default=8080, description="Bind port.")
    log_level: str = Field(default="info", description="uvicorn log level.")


settings = Settings()
