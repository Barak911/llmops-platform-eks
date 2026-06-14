# semantic-cache-proxy

An OpenAI-compatible semantic-similarity cache that sits between clients and
LiteLLM. On cache hit, returns a cached response in <20ms; on miss, forwards
the request to LiteLLM and stores the response keyed by `(tenant_id, system
prompt hash, embedding(user message))`.

## What it does

```
client ──POST /v1/chat/completions──► proxy ──(cache miss)──► LiteLLM
                                        │                       │
                                        │                       └─► vLLM / Anthropic / OpenRouter
                                        │
                                        ├─(cache hit)─► return cached body, ~10ms
                                        │              with X-Cache: HIT header
                                        │
                                        └─► Redis Stack (HNSW vector index)
                                                  KNN-1 within (tenant_id, system_hash) namespace
```

## Why each piece

| Decision | What we picked | Why |
|---|---|---|
| Proxy vs. LiteLLM built-in | **Custom proxy** | Full control over cache-key shape, observability, multi-tenant scoping |
| Embedding model | **sentence-transformers/all-MiniLM-L6-v2** (CPU) | Self-contained, ~5ms/embed, no external API |
| Vector store | **Redis Stack (RediSearch)** | Single component for cache + vector index, fits in RAM at this scale |
| Cache key | **(tenant_id, scope_hash, embed(user_msg))** where `scope_hash` folds in system prompt + model + sampling params + embedder + model_version | Per-tenant + per-scope isolation. Prevents cross-tenant leaks AND keeps "legal assistant" vs "coding assistant" (and `claude` vs `vllm`, `max_tokens:40` vs `2000`) responses separate. |

Full justification for each pick is in `../../k8s/semantic-cache/README.md`.

## Request handling (correctness rules)

Beyond the basic hit/miss flow:

- **Cacheability gate** — requests **bypass** the cache (no lookup, no store;
  `X-Cache: BYPASS`) when `temperature > PROXY_CACHE_MAX_TEMPERATURE`, a `tools`
  array is present, or the request carries **conversation history** (more than one
  user message, or any assistant message). The last is important: the cache key
  only captures the system prompt + the *last* user message, so two different
  multi-turn conversations whose final turn matches would otherwise collide and
  be served each other's answer. Single-shot Q&A is cached; multi-turn is not.
- **Versioned namespace** — the cache key folds in the model, sampling params,
  the embedding model, and `PROXY_MODEL_VERSION`. Bumping the version (or swapping
  the embedder) busts the cache instead of replaying stale answers until TTL.
- **Single-flight** — N concurrent identical misses coalesce: the first calls
  upstream, the rest re-check the cache under a per-key lock and hit it. This is
  **in-process (per pod)** — with multiple replicas, up to one upstream call *per
  replica* can still race on the same miss; collapsing the cross-replica stampede
  too would need a distributed (Redis `SETNX`) lock. The current proxy runs 2
  replicas for availability, so this is a best-effort guard, not a global one.
- **Fresh id per hit** — a served hit gets a new `id`/`created`, so downstream
  consumers that treat the response id as unique don't see collisions.
- **Upstream auth** — the proxy presents its OWN `PROXY_UPSTREAM_API_KEY` to
  LiteLLM (which requires a `master_key`); it never forwards client credentials.

## Local development

```bash
# Spin up proxy + Redis Stack
docker compose up --build

# In another terminal — send a cache-miss
curl -s http://localhost:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -H 'X-Tenant-Id: alice' \
  -d '{
    "model": "chat-default",
    "messages": [
      {"role": "system", "content": "Be brief."},
      {"role": "user", "content": "What is Kubernetes?"}
    ]
  }' -D /dev/stderr   # show response headers — first time: X-Cache: MISS

# Same request again — should now hit the cache
# (response identical, X-Cache: HIT)

# Tenant isolation — Bob sends the same prompt — should miss
curl -s http://localhost:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -H 'X-Tenant-Id: bob' \
  -d '{...same body...}' -D /dev/stderr  # X-Cache: MISS

# Inspect metrics
curl -s http://localhost:8080/metrics | grep cache_
```

## Configuration

All settings via env vars with prefix `PROXY_`. See `src/semantic_cache_proxy/config.py`
for the full list. Key ones:

| Var | Default | Notes |
|-----|---------|-------|
| `PROXY_UPSTREAM_URL` | `http://litellm.llm.svc.cluster.local:4000` | LiteLLM gateway |
| `PROXY_UPSTREAM_API_KEY` | `""` | Bearer token the proxy presents to LiteLLM (must match its `master_key`). The proxy authenticates with its own key, never the client's. |
| `PROXY_REDIS_URL` | `redis://localhost:6379` | Must have RediSearch module |
| `PROXY_SIMILARITY_THRESHOLD` | `0.92` | Cosine similarity needed for a hit |
| `PROXY_TTL_SECONDS` | `3600` | 0 = never expire |
| `PROXY_CACHE_MAX_TEMPERATURE` | `0.3` | Requests above this temperature (or with `tools`) bypass the cache entirely |
| `PROXY_MODEL_VERSION` | `v1` | Bump on a model/embedder change to bust the cache namespace |
| `PROXY_SINGLE_FLIGHT` | `true` | Coalesce concurrent identical misses into one upstream call |
| `PROXY_REQUIRE_TENANT_HEADER` | `true` | If false, all unscoped requests use `tenant=default` (sandbox only) |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | `""` | Empty = no OTel export. Set to the in-cluster Collector when deployed. |

## Tests

```bash
uv pip install -e ".[dev]"
pytest -v
```

The test that matters most: `tests/test_tenant_isolation.py`. It's the security
contract — if it ever fails, the proxy has a cross-tenant data leak. Don't ship
without it green.

`tests/test_integration_redis.py` runs `ensure_index → store → lookup` against a
**real** `redis-stack-server` container (via testcontainers; auto-skips when
Docker is absent). The mocked unit tests can't catch RediSearch-specific bugs —
this is the test that caught two of them: a `NOINDEX` field that wasn't
`SORTABLE` (index creation rejected), and the RESP3-vs-RESP2 protocol mismatch
where `redis-py >=8` made `FT.SEARCH` return a raw dict and every lookup silently
missed. The connection is pinned to `protocol=2` for exactly that reason — see
the comment in `main.py`.

## Production deployment

Manifests are in `../../k8s/semantic-cache/` and are reconciled by Argo CD as a
wave-2 Application (`gitops/apps/50-semantic-cache.yaml`) — no manual `kubectl
apply`. Bringing the cluster up (`make apply` in `infra/`) is enough; Argo syncs
the proxy + Redis Stack from git. The image it references comes from the
`build-proxy` GitHub Actions workflow (`ghcr.io/barak911/semantic-cache-proxy`).

## What's NOT in this version

- **Streaming responses.** `stream: true` is rejected with 400. Caching a
  streamed response semantically requires buffering server-side; deferred to
  a later iteration.
- **Cache-key cardinality limits.** A noisy tenant can fill cache memory.
  Production would add per-tenant entry caps + LRU eviction at the proxy level.
- **Adaptive similarity threshold.** Currently a single global float.
  Production would let each tenant tune its own threshold via a small admin
  API. (The `cache_similarity_score` histogram gives you the data to do this.)
- **PII redaction before storage.** Cached responses go to Redis as-is. For
  regulated workloads, add a redaction step here.

These are deliberate scope choices, not bugs.
