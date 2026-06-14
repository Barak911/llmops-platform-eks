# Semantic Cache Proxy

> **Status:** live under Argo CD as a wave-2 Application
> ([`gitops/apps/50-semantic-cache.yaml`](../../gitops/apps/50-semantic-cache.yaml)),
> alongside vLLM and LiteLLM. The image is published by the `build-proxy` GitHub
> Actions workflow (`ghcr.io/barak911/semantic-cache-proxy`). Validated against a
> real Redis Stack — see the integration test in
> [`services/semantic-cache-proxy/tests/`](../../services/semantic-cache-proxy/tests/test_integration_redis.py).

Custom FastAPI proxy in front of LiteLLM that returns cached responses for
semantically-similar prompts, scoped per `(tenant_id, scope_hash)` to
prevent cross-tenant data leaks.

Code: [`../../services/semantic-cache-proxy/`](../../services/semantic-cache-proxy/)

## Architecture

```
                             ┌───────────────────────────┐
                             │  semantic-cache-proxy     │
                             │  :8080 (OpenAI-compatible)│
client (X-Tenant-Id: alice) ─►                           ├─► LiteLLM ─► vLLM / Anthropic / OR
                             │  ┌─────────────────────┐  │
                             │  │ sentence-transformers│ │  (cache miss)
                             │  │ all-MiniLM-L6-v2     │ │
                             │  └─────────────────────┘  │
                             │  ┌─────────────────────┐  │
                             │  │ Redis Stack (HNSW)  │  │  (cache hit)
                             │  └─────────────────────┘  │
                             └───────────────────────────┘
```

Cache key: `(tenant_id, scope_hash, embed(user_message))`, where `scope_hash` =
`sha256(system_prompt + model + sampling params + embedding model + model_version)[:16]`.
Cache hit when cosine similarity ≥ `PROXY_SIMILARITY_THRESHOLD` (default 0.92)
within the namespace defined by the first two parts.

## Layout

```
k8s/semantic-cache/
├── 10-redis-stack.yaml                  # Redis Stack: Deployment + PVC + Service (not Helm)
├── 20-proxy-deployment.yaml             # 2 replicas, system nodegroup, topologySpread
├── 25-proxy-pdb.yaml                    # PodDisruptionBudget (minAvailable 1)
├── 30-proxy-service.yaml                # ClusterIP :8080
├── 40-proxy-servicemonitor.yaml         # Prometheus scrape config
├── 50-grafana-dashboard-cache.yaml      # 8-panel cache dashboard
└── README.md
```

The proxy source code is in `services/semantic-cache-proxy/`.

## Build + push the proxy image

In CI this is automatic: the `build-proxy` GitHub Actions workflow builds and
pushes `ghcr.io/barak911/semantic-cache-proxy` (tagged `0.1.0`, `latest`, and the
commit SHA) on every change under `services/semantic-cache-proxy/`. The manual
equivalent, for local iteration:

```bash
cd ../../services/semantic-cache-proxy
docker build -t ghcr.io/barak911/semantic-cache-proxy:0.1.0 .

# Login to GHCR (PAT with write:packages scope, one-time)
echo $GITHUB_TOKEN | docker login ghcr.io -u barak911 --password-stdin

docker push ghcr.io/barak911/semantic-cache-proxy:0.1.0
```

## Apply order

```bash
# 1. Redis Stack — a plain Deployment + PVC + Service (redis/redis-stack-server),
#    not a Helm chart. Uses the gp3 default StorageClass for the PVC.
kubectl apply -f 10-redis-stack.yaml

# 2. Proxy + PDB + Service + ServiceMonitor + Dashboard
kubectl apply -f 20-proxy-deployment.yaml
kubectl apply -f 25-proxy-pdb.yaml
kubectl apply -f 30-proxy-service.yaml
kubectl apply -f 40-proxy-servicemonitor.yaml
kubectl apply -f 50-grafana-dashboard-cache.yaml

# Watch the proxy come up — first pod start needs to load the embedding model (~5s)
kubectl rollout status -n llm deploy/semantic-cache-proxy --timeout=120s
```

## Smoke test (cache miss → hit → tenant isolation)

```bash
kubectl port-forward -n llm svc/semantic-cache-proxy 8080:8080 &

# First request from Alice — should be MISS (header X-Cache: MISS)
curl -s http://localhost:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -H 'X-Tenant-Id: alice' \
  -d '{"model":"chat-default","messages":[{"role":"user","content":"Define Kubernetes."}]}' \
  -D /dev/stderr | jq '.choices[0].message.content[0:60]'

# Same request again — should be HIT (X-Cache: HIT), ~10ms
curl -s http://localhost:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -H 'X-Tenant-Id: alice' \
  -d '{"model":"chat-default","messages":[{"role":"user","content":"Define Kubernetes."}]}' \
  -D /dev/stderr | jq '.choices[0].message.content[0:60]'

# Bob with the same prompt — MUST be MISS (proves tenant isolation in production)
curl -s http://localhost:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -H 'X-Tenant-Id: bob' \
  -d '{"model":"chat-default","messages":[{"role":"user","content":"Define Kubernetes."}]}' \
  -D /dev/stderr | jq '.choices[0].message.content[0:60]'

# No tenant header at all — must be 400
curl -i -s http://localhost:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"chat-default","messages":[{"role":"user","content":"Hi"}]}' | head -3
```

## Key metrics to verify after the drill

```bash
kubectl port-forward -n observability svc/kube-prometheus-stack-prometheus 9090:9090 &

# Hit rate over the last 5m
curl -s 'http://localhost:9090/api/v1/query?query=sum(rate(cache_requests_total{result="hit"}[5m]))/sum(rate(cache_requests_total{result=~"hit|miss"}[5m]))' | jq

# Tokens saved (the FinOps metric)
curl -s 'http://localhost:9090/api/v1/query?query=sum(cache_tokens_saved_total)' | jq

# Phase latency breakdown — cache hits should be ~1000× faster than misses
curl -s 'http://localhost:9090/api/v1/query?query=histogram_quantile(0.95,sum%20by(le,phase)(rate(cache_phase_latency_seconds_bucket[5m])))' | jq
```

## Captured drill (write this after first deploy)

`docs/semantic-cache-drill.md` — mirrors `docs/failover-drill.md`.
Should contain:

- Baseline: 5 unique prompts × 1 each = 5 misses, hit rate 0%
- Repetition: 5 unique prompts × 4 repeats = 20 hits + 5 misses, hit rate 80%
- Cost savings: total `cache_tokens_saved_total`, multiplied by per-token cost
- Latency comparison: hit p95 vs miss p95 (~600× speedup target)
- Tenant isolation: same prompt under Alice vs Bob — both should produce MISS independently

## What's not in this version

- Streaming response caching — `stream: true` is rejected (planned later)
- Cache size caps per tenant — a noisy tenant can dominate Redis memory
- PII redaction before storage — for regulated workloads, deferred
