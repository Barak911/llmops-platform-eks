# vLLM Serving (Llama 3.1 8B Instruct)

OpenAI-compatible LLM inference endpoint, served on a **Karpenter-provisioned GPU node** (g5/g6, spot+on-demand, scale-to-zero — see [`../karpenter/`](../karpenter/)).

> **Deployed by GitOps.** In normal operation Argo CD reconciles this directory
> from git (`gitops/apps/20-vllm.yaml`) — you don't apply it by hand. The
> `kubectl apply` below is the manual/dev path for working on these manifests in
> isolation.

## Apply order (manual / dev)

```bash
kubectl apply -f .
```

Everything (PVC, Deployment, Service) is in this directory; the `llm` namespace is owned centrally by `gitops/namespaces/`.

### About the `hf-token` Secret

The Deployment references a Secret named `hf-token` in the `llm` namespace. **You don't create it manually** — it's hydrated automatically by External Secrets Operator from the AWS Secrets Manager entry `llmops/hf-token`. See [`../eso/`](../eso/) for the ExternalSecret CR and the one-time AWS Secrets Manager bootstrap.

If you've torn the cluster down and rebuilt it, the Secret will reappear within ~10 seconds of `kubectl apply -f ../eso/`. No manual `kubectl create secret` needed.

## What happens next

1. PVC stays `Pending` until the pod schedules (`WaitForFirstConsumer` binding mode).
2. Pod stays `Pending` while **Karpenter** provisions a GPU node from the g5/g6 × multi-AZ × spot+on-demand pool (~60-90s).
3. Pod becomes `Running` but `0/1 Ready` while vLLM downloads ~16 GB of Llama 3.1 weights (~5-10 min on first boot — cached on the PVC after that).
4. Pod becomes `1/1 Ready` once the `/health` endpoint responds, then serves at ~190 tok/s aggregate under concurrent load.

> If no GPU capacity is available (all pools exhausted), the pod stays `Pending`
> and the platform degrades gracefully — the LiteLLM gateway keeps serving via
> the Anthropic/OpenRouter fallback.

Watch progress:
```bash
kubectl get pods -n llm -w
kubectl logs -n llm -l app=vllm -f
```

## Smoke test

```bash
kubectl port-forward -n llm svc/vllm 8000:8000 &

curl http://localhost:8000/v1/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "meta-llama/Llama-3.1-8B-Instruct",
    "prompt": "Explain Kubernetes in one sentence:",
    "max_tokens": 60,
    "temperature": 0.7
  }'
```

For streaming:
```bash
curl http://localhost:8000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "meta-llama/Llama-3.1-8B-Instruct",
    "messages": [{"role": "user", "content": "Hello"}],
    "stream": true
  }'
```

## Key tuning parameters

| Flag | Value | Rationale |
|------|-------|-----------|
| `--dtype=bfloat16` | BF16 | Matches Llama 3.1's native dtype (avoids fp16 activation-overflow edge cases); ~16 GB of weights leaves ~6 GB for KV cache on the 24 GB A10G/L4. |
| `--max-model-len=8192` | 8K tokens | Llama 3.1 supports 128K, but each cached token costs ~128 KB (GQA: 32 layers × 8 KV-heads × 128 head-dim × K+V × 2 bytes bf16). 8K keeps headroom for concurrent sequences. |
| `--max-num-seqs=64` | 64 | Continuous-batching ceiling. Higher = more throughput, less per-request latency budget. |
| `--gpu-memory-utilization=0.90` | 90% | vLLM reserves 90% of VRAM. 100% risks OOM on transient allocations. |
| `--enable-prefix-caching` | on | Reuses KV blocks across requests that share a prompt prefix. Huge win for templated prompts. |
