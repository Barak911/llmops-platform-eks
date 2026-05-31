# Observability Stack

Production-style LLM telemetry: metrics in Prometheus + Grafana, traces in
Langfuse-ready OpenTelemetry Collector that decouples app code from any
specific backend.

> **Deployed by GitOps** — Argo CD installs kube-prometheus-stack (Helm) and the
> ServiceMonitors/dashboards/OTel Collector via `gitops/apps/30-kube-prometheus-stack.yaml`
> and `40-observability-config.yaml`. The `helm`/`kubectl` commands below are the
> manual/dev path.

```
LiteLLM   ──OTLP traces──►  ┐
                            ├── OTel Collector ──► Langfuse  (stretch — stubbed)
vLLM      ──/metrics─────►  │                  └──► Prometheus ──► Grafana
                            ┘
```

**Status:** the metrics path and trace ingestion path are live and validated. Langfuse deployment is the stretch goal — Collector emits traces toward a placeholder Langfuse endpoint until the Helm chart is installed.

## Layout

```
k8s/observability/
├── 00-namespace.yaml
├── 10-prometheus-stack-values.yaml      # values for kube-prometheus-stack Helm chart
├── 20-grafana-dashboard-llm.yaml        # custom LLM dashboard (auto-imported)
├── 30-vllm-servicemonitor.yaml          # tell Prometheus to scrape vLLM /metrics
├── 40-litellm-servicemonitor.yaml       # tell Prometheus to scrape LiteLLM /metrics
├── 50-otel-collector.yaml               # OTel Collector deployment + config + Service
├── 60-langfuse-values.yaml              # values for langfuse Helm chart (optional/stretch)
├── 70-prometheus-rules.yaml             # PrometheusRules: fallback-rate, TTFT p95, Pending GPU, KV-cache, vLLM-down
└── README.md
```

## Apply order

```bash
# Namespace first
kubectl apply -f 00-namespace.yaml

# 1. Metrics — kube-prometheus-stack via Helm (creates the Prometheus Operator,
#    Prometheus, Grafana, Alertmanager, node-exporter, kube-state-metrics)
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo update
helm upgrade --install kube-prometheus-stack \
  prometheus-community/kube-prometheus-stack \
  --namespace observability \
  --version 65.5.0 \
  -f 10-prometheus-stack-values.yaml \
  --timeout 10m

# 2. Stub Langfuse OTLP auth secret. Replace with real value when/if Langfuse
#    is deployed (see "Get Langfuse OTLP auth" section at the bottom).
kubectl create secret generic langfuse-otel-auth \
  --namespace=observability \
  --from-literal=basic-auth="$(echo -n 'pk_stub:sk_stub' | base64)" \
  --dry-run=client -o yaml | kubectl apply -f -

# 3. Dashboard + ServiceMonitors + OTel Collector + alerting rules
kubectl apply -f 20-grafana-dashboard-llm.yaml
kubectl apply -f 30-vllm-servicemonitor.yaml
kubectl apply -f 40-litellm-servicemonitor.yaml
kubectl apply -f 50-otel-collector.yaml
kubectl apply -f 70-prometheus-rules.yaml

# 4. (Stretch) Langfuse via Helm
helm repo add langfuse https://langfuse.github.io/langfuse-k8s
helm repo update
helm upgrade --install langfuse langfuse/langfuse \
  --namespace observability \
  --version 1.2.0 \
  -f 60-langfuse-values.yaml \
  --timeout 15m
# After Langfuse is up, follow "Get Langfuse OTLP auth" below to replace the
# stub secret with real basic-auth credentials; OTel Collector picks it up on
# next env refresh (~30s).
```

## LiteLLM OTel emission

**No action needed** — the LiteLLM Deployment in [`litellm/10-litellm-deployment.yaml`](../litellm/10-litellm-deployment.yaml) already declares the required env vars (`OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_EXPORTER_OTLP_PROTOCOL`, `OTEL_SERVICE_NAME`, `OTEL_RESOURCE_ATTRIBUTES`), and the ConfigMap declares `callbacks: ["prometheus", "otel"]`. Traces start flowing on the next request.

## Get Langfuse OTLP auth (only after Langfuse Helm chart is up)

```bash
# Port-forward Langfuse, open http://localhost:3000, sign up, create a project.
# Settings → API Keys → New: copy pk_xxx and sk_xxx.
echo -n "pk_xxx:sk_xxx" | base64
# Replace the placeholder Secret:
kubectl create secret generic langfuse-otel-auth \
  --namespace=observability \
  --from-literal=basic-auth="<base64-string-from-above>" \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl rollout restart -n observability deploy/otel-collector
```

## Smoke tests

### Grafana
```bash
kubectl port-forward -n observability svc/kube-prometheus-stack-grafana 3001:80 &
open http://localhost:3001
# Credentials come from the ESO-managed `grafana-admin` Secret (sourced from
# AWS Secrets Manager `llmops/grafana-admin`) — no static password in git:
#   kubectl get secret grafana-admin -n observability -o jsonpath='{.data.admin-user}'     | base64 -d
#   kubectl get secret grafana-admin -n observability -o jsonpath='{.data.admin-password}' | base64 -d
# Navigate to: Dashboards → LLM Platform — vLLM + LiteLLM
```

### Prometheus
```bash
kubectl port-forward -n observability svc/kube-prometheus-stack-prometheus 9090:9090 &
open http://localhost:9090/targets
# Verify vllm and litellm targets are UP.
# Try queries:
#   histogram_quantile(0.95, sum by(le) (rate(vllm:time_to_first_token_seconds_bucket[5m])))
#   sum by (model) (rate(litellm_requests_metric_total[1m]))
#   vllm:gpu_cache_usage_perc
```

### End-to-end trace test
```bash
kubectl port-forward -n llm svc/litellm 4000:4000 &

# Send a few prompts to generate metrics and traces
for i in {1..5}; do
  curl -s http://localhost:4000/v1/chat/completions \
    -H 'Content-Type: application/json' \
    -d '{
      "model": "chat-default",
      "messages": [{"role": "user", "content": "Say a number from 1 to 100."}]
    }' | jq '.choices[0].message.content, .model'
done

# Then verify:
# - Grafana dashboard shows non-zero TTFT, TPS, request rate
# - (If Langfuse deployed) traces appear in Langfuse UI
```

## Key LLM-native PromQL queries

| Query | Meaning |
|-------|---------|
| `histogram_quantile(0.95, sum by(le) (rate(vllm:time_to_first_token_seconds_bucket[5m])))` | TTFT p95 — the user-felt latency |
| `rate(vllm:time_per_output_token_seconds_count[5m]) / rate(vllm:time_per_output_token_seconds_sum[5m])` | Tokens-per-second (averaged inter-token latency) |
| `vllm:gpu_cache_usage_perc` | KV cache utilization — high = leave room for more concurrency |
| `vllm:num_requests_waiting` | Queue depth — sustained nonzero = need to scale |
| `sum by (model) (rate(litellm_requests_metric_total[1m]))` | Request rate per backend model |
| `sum by (litellm_model_name) (rate(litellm_deployment_total_requests_total[1m]) - rate(litellm_deployment_success_responses_total[1m]))` | Per-deployment failure rate — spikes here precede fallback fires |
| `sum(litellm_spend_metric_total)` | Total $ spent across all providers |

## Why the OTel Collector instead of LiteLLM → Langfuse directly

1. **Decoupling.** Swap Langfuse for Datadog, Honeycomb, or Tempo by editing one config file. App code is provider-agnostic.
2. **Sampling / filtering / redaction.** Apply privacy policies (drop PII fields from traces) in one place.
3. **Backpressure.** Collector batches and buffers — protects downstream backends from spikes.
4. **Industry-standard pattern.** Running an OTel Collector between apps and backends is the conventional production setup.
