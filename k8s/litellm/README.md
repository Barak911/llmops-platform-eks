# LiteLLM Gateway with Multi-Provider Failover

OpenAI-compatible proxy that routes requests preferentially to the local vLLM,
falling back to Anthropic and then OpenRouter on errors / timeouts / rate limits.

> **Deployed by GitOps** — Argo CD reconciles this directory from git
> (`gitops/apps/21-litellm.yaml`). The `kubectl`/`helm` commands below are the
> manual/dev path. Provider keys come from AWS Secrets Manager via ESO.

## Architecture

```
client (OpenAI SDK) ──► LiteLLM :4000 ──► [primary]  vLLM (Llama 3.1 8B, local)
                                        ──► [fallback 1] Anthropic Claude Haiku
                                        ──► [fallback 2] OpenRouter (any model)
```

Clients only ever talk to `litellm.llm.svc.cluster.local:4000` and reference the
model name `chat-default`. Which provider actually serves the request is
opaque — that's the whole point of a gateway.

## Apply order

```bash
kubectl apply -f .
```

### About the `litellm-provider-keys` Secret

The Deployment references a Secret named `litellm-provider-keys` in the `llm` namespace, containing `ANTHROPIC_API_KEY`, `OPENROUTER_API_KEY`, and `LITELLM_MASTER_KEY`. **You don't create it manually** — it's hydrated by External Secrets Operator from the AWS Secrets Manager entry `llmops/litellm-keys` (stored as a JSON object, ESO flattens its keys). See [`../eso/`](../eso/) for the ExternalSecret CR and the one-time AWS Secrets Manager bootstrap.

### Authentication

`general_settings.master_key` is set (`os.environ/LITELLM_MASTER_KEY`), so **every request must present `Authorization: Bearer <master_key>`** — otherwise LiteLLM returns 401. This is the boundary that stops any pod in the cluster from spending the provider keys directly. The semantic-cache proxy authenticates with the same key (its `PROXY_UPSTREAM_API_KEY`, from the same ESO secret) and does **not** forward client credentials upstream. Per-tenant **virtual keys** (scoped budgets + rate limits) are the next step; they require a Postgres `DATABASE_URL`, which this sandbox doesn't run.

### What the ConfigMap declares

`00-litellm-config.yaml` declares three telemetry callbacks worth highlighting:

```yaml
litellm_settings:
  callbacks: ["prometheus", "otel"]
```

- `prometheus` exposes `/metrics` for the LiteLLM ServiceMonitor to scrape
- `otel` emits OTLP traces to the in-cluster Collector. Endpoint comes from the `OTEL_EXPORTER_OTLP_*` env vars on the Deployment.

## Smoke tests

```bash
# Port-forward
kubectl port-forward -n llm svc/litellm 4000:4000 &

# The gateway requires the master key on every request (401 without it).
KEY=$(kubectl get secret -n llm litellm-provider-keys -o jsonpath='{.data.LITELLM_MASTER_KEY}' | base64 -d)

# 1. List models (should show chat-default, claude-haiku, openrouter-llama)
curl -s http://localhost:4000/v1/models -H "Authorization: Bearer $KEY" | jq

# 2. Send a prompt — should route to vLLM (local)
curl -s http://localhost:4000/v1/chat/completions \
  -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "chat-default",
    "messages": [{"role": "user", "content": "Say hello in exactly 5 words."}]
  }' | jq

# 3. Streaming (Server-Sent Events) end-to-end test
curl -N http://localhost:4000/v1/chat/completions \
  -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "chat-default",
    "messages": [{"role": "user", "content": "Count to 5 with one word each line."}],
    "stream": true
  }'
```

## Failover drill

This is the proof that your gateway actually fails over — not just routes.

```bash
# Take vLLM offline
kubectl scale deployment vllm -n llm --replicas=0

# Same request to LiteLLM. Should now succeed via Anthropic Claude fallback.
curl -s http://localhost:4000/v1/chat/completions \
  -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "chat-default",
    "messages": [{"role": "user", "content": "Who is serving this response?"}]
  }' | jq '.choices[0].message.content, .model'

# Bring vLLM back; subsequent requests return to the primary.
kubectl scale deployment vllm -n llm --replicas=1
```

## Routing behavior

| Failure mode | LiteLLM behavior |
|--------------|------------------|
| HTTP 5xx from primary | retry `num_retries=1`, then fall through to next provider in `fallbacks` chain |
| Timeout (`>30s`) | same as 5xx |
| 429 rate-limit | provider added to cooldown for `cooldown_time=60s`, request retried on next provider |
| Network error | fall through immediately |

## Tuning levers (in `00-litellm-config.yaml`)

| Setting | Value | Effect |
|---------|-------|--------|
| `num_retries` | 1 | how many times to retry same provider before falling through (kept low so the failover tail stays short — see [`docs/failover-drill.md`](../../docs/failover-drill.md)) |
| `allowed_fails` | 1 | failures before a deployment is pulled from rotation |
| `timeout` | 30s | per-request ceiling |
| `cooldown_time` | 60s | how long a flapping provider is removed from rotation |
| `routing_strategy` | `simple-shuffle` | within same model name, distribute evenly. Switch to `usage-based-routing-v2` for cost optimization. |
| `drop_params` | true | silently strip params the fallback provider doesn't support (e.g., vLLM-specific flags when calling Anthropic) |
