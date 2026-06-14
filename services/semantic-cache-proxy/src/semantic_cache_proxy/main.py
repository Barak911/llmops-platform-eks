"""FastAPI application — the semantic cache proxy.

Request flow for POST /v1/chat/completions:

    1. Validate X-Tenant-Id header (or reject with 400 if required).
    2. Extract cache-key parts: (tenant, scope_hash, user_msg).
    3. Embed user_msg.
    4. Lookup in Redis under (tenant, scope_hash) namespace, KNN-1.
    5a. HIT (similarity >= threshold) → return cached response, increment
        tokens_saved_total by the response's completion_tokens.
    5b. MISS → forward to LiteLLM, store the response in Redis, return it.

The proxy is OpenAI-compatible: clients use the OpenAI SDK with
base_url=http://semantic-cache-proxy:8080 and pass `X-Tenant-Id` as a
custom header (e.g., via `default_headers` in the SDK config).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import redis.asyncio as redis
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from .cache import CacheHit, SemanticCache
from .config import settings
from .embeddings import Embedder
from .keys import CacheKeyParts, parts_from_chat_request
from .metrics import (
    cache_requests,
    cache_tokens_saved,
    cache_upstream_calls,
    time_phase,
)
from .single_flight import SingleFlight
from .upstream import UpstreamClient

logger = logging.getLogger(__name__)

# Tenant ids are interpolated into the RediSearch TAG filter, whose query
# syntax supports wildcards (*), alternation (|), and braces — so an
# unvalidated value like "ali*" or "alice|bob" could match other tenants'
# entries. Only this charset is accepted; everything else is rejected.
TENANT_ID_RE = re.compile(r"[a-zA-Z0-9_-]{1,64}")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Startup / shutdown — load embedder, connect to Redis, ensure index."""
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    logger.info("starting semantic-cache-proxy")

    app.state.embedder = Embedder(settings.embedding_model, settings.embedding_dim)

    # protocol=2 (RESP2) is REQUIRED: redis-py >=8 negotiates RESP3 by default,
    # under which FT.SEARCH returns a raw dict instead of a Result object — the
    # search-result parsing then breaks and every cache lookup silently misses.
    redis_client = redis.from_url(settings.redis_url, decode_responses=False, protocol=2)
    app.state.cache = SemanticCache(
        redis_client,
        index_name=settings.redis_index_name,
        key_prefix=settings.redis_key_prefix,
        embedding_dim=settings.embedding_dim,
        similarity_threshold=settings.similarity_threshold,
        ttl_seconds=settings.ttl_seconds,
    )
    await app.state.cache.ensure_index()

    app.state.upstream = UpstreamClient(
        settings.upstream_url, settings.upstream_timeout_seconds, settings.upstream_api_key
    )
    app.state.single_flight = SingleFlight()

    if not settings.upstream_api_key:
        logger.warning(
            "PROXY_UPSTREAM_API_KEY is unset — the proxy will call LiteLLM "
            "without auth. Only valid if LiteLLM has no master_key (local dev)."
        )

    if not settings.require_tenant_header:
        logger.warning(
            "require_tenant_header=False — unscoped requests share one 'default' "
            "tenant cache. Safe only for trusted single-tenant use."
        )

    logger.info("startup complete")
    yield
    logger.info("shutdown")
    await app.state.upstream.close()
    await redis_client.aclose()


def _setup_tracing(fastapi_app: FastAPI) -> None:
    """Wire OpenTelemetry tracing when an OTLP endpoint is configured.

    No-op if OTEL_EXPORTER_OTLP_ENDPOINT is unset, so local runs and tests
    don't require a collector. Instruments FastAPI (server spans) and the
    HTTPX client used to call LiteLLM (client spans), so a request's full
    path through the proxy shows up as one trace.
    """
    endpoint = settings.otel_exporter_otlp_endpoint
    if not endpoint:
        return
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(
        resource=Resource.create({"service.name": settings.otel_service_name})
    )
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
    trace.set_tracer_provider(provider)
    FastAPIInstrumentor.instrument_app(fastapi_app)
    HTTPXClientInstrumentor().instrument()
    logger.info("OpenTelemetry tracing enabled → %s", endpoint)


app = FastAPI(
    title="semantic-cache-proxy",
    version="0.1.0",
    description="OpenAI-compatible semantic cache in front of LiteLLM",
    lifespan=lifespan,
)
_setup_tracing(app)


# ---------- Health probes ----------

@app.get("/health/liveness")
async def liveness() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/health/readiness")
async def readiness(request: Request) -> dict[str, str]:
    # Embedder must be loaded; Redis must be reachable; upstream reachability
    # is intentionally NOT checked here (LiteLLM being down doesn't make us
    # unready — we can still serve from cache).
    try:
        await request.app.state.cache._r.ping()
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"redis unreachable: {e}") from e
    return {"status": "ready"}


# ---------- Prometheus ----------

@app.get("/metrics")
async def metrics() -> Response:
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


# ---------- Passthrough ----------

@app.get("/v1/models")
async def list_models(request: Request) -> dict[str, Any]:
    return await request.app.state.upstream.list_models()


# ---------- The interesting endpoint ----------


def _msg_digest(msg: str) -> str:
    """Stable short digest of the user message, for the single-flight key."""
    return hashlib.sha256(msg.encode("utf-8")).hexdigest()[:16]


def _should_bypass(body: dict[str, Any], max_temperature: float) -> bool:
    """Whether a request is too risky to cache.

    Bypasses: tool-calling, high-temperature sampling, and **multi-turn requests**.
    The cache key only captures the system prompt + the LAST user message, so two
    different conversations whose final user turn happens to match would collide
    and could be served each other's (context-dependent) answer. A wrong cached
    answer is worse than a miss, so anything with conversation history bypasses.
    """
    if body.get("tools"):
        return True
    messages = body.get("messages", [])
    user_turns = sum(1 for m in messages if m.get("role") == "user")
    has_assistant = any(m.get("role") == "assistant" for m in messages)
    if user_turns > 1 or has_assistant:
        return True
    temperature = body.get("temperature")
    return temperature is not None and float(temperature) > max_temperature


def _hit_response(
    hit: CacheHit, *, tenant_present: str, parts: CacheKeyParts, coalesced: bool = False
) -> JSONResponse:
    """Build (and meter) the response for a cache hit."""
    cache_requests.labels(result="hit", tenant_present=tenant_present).inc()
    saved = hit.response_body.get("usage", {}).get("completion_tokens", 0)
    cache_tokens_saved.labels(model=hit.response_body.get("model", "unknown")).inc(saved)
    # Fresh id/created per served hit: downstream consumers that treat the
    # response `id` as unique (logging, idempotency, trace correlation) must not
    # collide just because two requests hit the same cached entry. (lookup()
    # returns a freshly-decoded dict each time, so this mutation is local.)
    body = dict(hit.response_body)
    body["id"] = f"chatcmpl-{uuid.uuid4().hex}"
    body["created"] = int(time.time())
    logger.info(
        "HIT%s tenant=%s sim=%.3f saved_tokens=%d",
        " (coalesced)" if coalesced else "",
        parts.tenant_id, hit.similarity, saved,
    )
    return JSONResponse(content=body, headers={"X-Cache": "HIT"})


async def _forward_to_upstream(request: Request, body: dict[str, Any]) -> dict[str, Any]:
    """Forward to LiteLLM and return its response body (502 on upstream error).

    The client's Authorization header is deliberately NOT forwarded — the proxy
    authenticates to LiteLLM with its own configured key (set on the upstream
    client), so client credentials never reach LiteLLM or the providers behind it.
    """
    forward_headers = {"content-type": "application/json"}
    with time_phase("upstream"):
        try:
            response_body = await request.app.state.upstream.chat_completions(
                body, forward_headers=forward_headers
            )
        except Exception as e:
            cache_upstream_calls.labels(result="error").inc()
            raise HTTPException(status_code=502, detail=f"upstream error: {e}") from e
    cache_upstream_calls.labels(result="success").inc()
    return response_body


def _is_cacheable_response(response_body: dict[str, Any]) -> bool:
    """Whether an upstream response is safe to cache (anti-poisoning).

    A semantic cache replays a stored entry to *near* requests for the whole TTL,
    so one bad entry poisons many lookups. Refuse to cache:
      - truncated completions (`finish_reason == "length"` — the answer is cut off),
      - responses with no `usage` block (error-ish / unexpected shape).
    The client still gets the response; we just don't persist it.
    """
    choices = response_body.get("choices") or []
    if any(c.get("finish_reason") == "length" for c in choices):
        return False
    return bool(response_body.get("usage"))


async def _store_quietly(
    request: Request, parts: CacheKeyParts, embedding: Any, response_body: dict[str, Any]
) -> None:
    """Store a cache entry; a storage failure is non-fatal (we already have the answer)."""
    if not _is_cacheable_response(response_body):
        logger.info(
            "not caching response (truncated or missing usage) tenant=%s", parts.tenant_id
        )
        return
    try:
        await request.app.state.cache.store(
            tenant=parts.tenant_id,
            scope_hash=parts.scope_hash,
            user_msg=parts.user_message,
            embedding=embedding,
            response_body=response_body,
        )
    except Exception as e:
        logger.warning("failed to store cache entry: %s", e)


@app.post("/v1/chat/completions")
async def chat_completions(
    request: Request,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
) -> JSONResponse:
    """Cache-aware chat completion endpoint.

    Streaming (`stream: true`) is rejected — this version of the proxy only
    supports non-streaming responses because caching a partial stream is
    semantically meaningless and buffering full streams server-side has
    latency consequences worth a separate iteration.
    """
    with time_phase("total"):
        # ---- 1. Tenant gate ----
        if settings.require_tenant_header and not x_tenant_id:
            cache_requests.labels(result="rejected", tenant_present="no").inc()
            raise HTTPException(
                status_code=400,
                detail="X-Tenant-Id header is required. Set require_tenant_header=False to disable.",
            )
        tenant = x_tenant_id or "default"
        if not TENANT_ID_RE.fullmatch(tenant):
            cache_requests.labels(result="rejected", tenant_present="yes").inc()
            raise HTTPException(
                status_code=400,
                detail="X-Tenant-Id must match ^[a-zA-Z0-9_-]{1,64}$.",
            )
        tenant_present = "yes" if x_tenant_id else "no"

        body = await request.json()

        if body.get("stream", False):
            raise HTTPException(
                status_code=400,
                detail="Streaming responses are not supported by this proxy. Set stream=false.",
            )

        # ---- 2. Cacheability gate ----
        # High-temperature sampling and tool-calling responses are not safely
        # replayable: returning one sampled answer for a near-duplicate creative
        # prompt is wrong, and a cached tool call can be stale for a new request.
        # Such requests bypass the cache entirely (no lookup, no store).
        if _should_bypass(body, settings.cache_max_temperature):
            cache_requests.labels(result="bypass", tenant_present=tenant_present).inc()
            response_body = await _forward_to_upstream(request, body)
            return JSONResponse(content=response_body, headers={"X-Cache": "BYPASS"})

        # ---- 3. Extract cache-key parts ----
        try:
            parts = parts_from_chat_request(
                body,
                tenant_id=tenant,
                embedding_model=settings.embedding_model,
                model_version=settings.model_version,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

        # ---- 4. Embed ----
        # encode() is synchronous CPU (torch) work — run it in the default
        # thread pool so it doesn't block the event loop for other requests.
        with time_phase("embed"):
            embedding = await asyncio.get_running_loop().run_in_executor(
                None, request.app.state.embedder.encode, parts.user_message
            )

        # ---- 5. Lookup ----
        with time_phase("redis"):
            hit = await request.app.state.cache.lookup(
                tenant=parts.tenant_id,
                scope_hash=parts.scope_hash,
                embedding=embedding,
            )
        if hit:
            return _hit_response(hit, tenant_present=tenant_present, parts=parts)

        # ---- 6. Miss ----
        # Single-flight: coalesce concurrent identical misses so only the first
        # calls upstream; the rest re-check the cache under the lock and hit it.
        if settings.single_flight:
            flight_key = (
                f"{parts.tenant_id}:{parts.scope_hash}:{_msg_digest(parts.user_message)}"
            )
            async with request.app.state.single_flight(flight_key):
                with time_phase("redis"):
                    hit = await request.app.state.cache.lookup(
                        tenant=parts.tenant_id,
                        scope_hash=parts.scope_hash,
                        embedding=embedding,
                    )
                if hit:
                    return _hit_response(
                        hit, tenant_present=tenant_present, parts=parts, coalesced=True
                    )
                cache_requests.labels(result="miss", tenant_present=tenant_present).inc()
                response_body = await _forward_to_upstream(request, body)
                await _store_quietly(request, parts, embedding, response_body)
        else:
            cache_requests.labels(result="miss", tenant_present=tenant_present).inc()
            response_body = await _forward_to_upstream(request, body)
            await _store_quietly(request, parts, embedding, response_body)

        return JSONResponse(content=response_body, headers={"X-Cache": "MISS"})
