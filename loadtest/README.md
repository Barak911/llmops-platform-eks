# Load test (k6)

Drives concurrent traffic through the LiteLLM gateway → vLLM to capture real
throughput/latency numbers (instead of informal ones). See
[`k6-chat.js`](k6-chat.js).

## Run it

**Locally, against a port-forwarded gateway:**

```bash
kubectl port-forward -n llm svc/litellm 4000:4000 &
KEY=$(kubectl get secret -n llm litellm-provider-keys -o jsonpath='{.data.LITELLM_MASTER_KEY}' | base64 -d)

LITELLM_MASTER_KEY="$KEY" VUS=8 k6 run loadtest/k6-chat.js
```

**In-cluster (no local k6, no port-forward)** — run k6 as a Job that hits the
service DNS directly, which is also the more representative network path:

```bash
kubectl create configmap k6-chat --from-file=k6-chat.js=loadtest/k6-chat.js -n llm
KEY=$(kubectl get secret -n llm litellm-provider-keys -o jsonpath='{.data.LITELLM_MASTER_KEY}' | base64 -d)
kubectl run k6 -n llm --restart=Never --image=grafana/k6:latest \
  --env LLM_BASE=http://litellm.llm.svc.cluster.local:4000 \
  --env LITELLM_MASTER_KEY="$KEY" \
  --overrides='{"spec":{"containers":[{"name":"k6","image":"grafana/k6:latest","command":["k6","run","/scripts/k6-chat.js"],"env":[{"name":"LLM_BASE","value":"http://litellm.llm.svc.cluster.local:4000"},{"name":"LITELLM_MASTER_KEY","value":"'"$KEY"'"}],"volumeMounts":[{"name":"s","mountPath":"/scripts"}]}],"volumes":[{"name":"s","configMap":{"name":"k6-chat"}}]}}'
kubectl logs -n llm k6 -f
```

## Knobs (env vars)

| Var | Default | Meaning |
|-----|---------|---------|
| `VUS` | 8 | concurrent virtual users during the hold window |
| `MAX_TOKENS` | 128 | completion length per request |
| `LLM_BASE` | `http://localhost:4000` | gateway base URL |
| `LITELLM_MASTER_KEY` | — | Bearer token (required; gateway returns 401 without it) |

## Reading the result

k6 prints `llm_completion_tokens` (total generated) and the run duration.
**Aggregate tokens/sec = `llm_completion_tokens` ÷ measurement-window seconds.**
`llm_request_latency_ms` gives end-to-end p50/p95; `http_req_failed` the error rate.
The captured run lives in [`../docs/load-test-drill.md`](../docs/load-test-drill.md).
