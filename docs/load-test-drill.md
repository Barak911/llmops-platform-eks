# Load-Test Drill — Captured Run

**Date:** 2026-06-13 10:30 UTC
**Cluster:** `llmops-sandbox` (EKS 1.35, `us-west-2`)
**Goal:** Replace the informal "~190 tok/s aggregate" throughput note with a
captured benchmark — real numbers, stated methodology.

This is a real, captured run. The harness is [`loadtest/k6-chat.js`](../loadtest/k6-chat.js)
(see [`loadtest/README.md`](../loadtest/README.md) to reproduce).

---

## Setup

| Component | Value |
|---|---|
| GPU node | `g6.2xlarge` — NVIDIA **L4** (24 GB), Karpenter-provisioned, on-demand |
| Serving | vLLM 0.7.3, Llama 3.1 8B Instruct, `--dtype=bfloat16`, `--max-num-seqs=64` |
| Path under test | client → **LiteLLM gateway** → vLLM primary (master-key auth on) |
| Tool | k6 0.55, in-cluster Job (hits `litellm.llm.svc` directly — no port-forward) |
| Load profile | 8 VUs, 30s ramp → **3 min steady hold** → 15s ramp-down |
| Request | `chat-default`, 8 varied prompts, `temperature=0`, `max_tokens=128` |

`temperature=0` + distinct prompts: deterministic but non-identical, so requests
exercise the GPU rather than collapsing into one answer. Run through LiteLLM (not
the cache proxy) to measure the **serving** path, not cache hits — which also
exercises the master-key auth boundary on every request.

---

## Client-side result (k6)

```
checks ......................: 100.00%  215/215   (status is 200)
http_req_failed .............: 0.00%    0/215
http_reqs ...................: 215      0.93 req/s
llm_completion_tokens .......: 24593    106.4 tok/s   (run average, incl. ramp)
llm_completion_tokens_per_req: med 128  (most requests hit the 128-token cap)
http_req_duration (e2e) .....: med 8.33s  p95 8.70s  max 8.77s
```

215 completions, **zero failures**, every response a 200 through the
authenticated gateway.

## Server-side result (Prometheus, sampled mid-hold at 8 concurrent)

| Metric | Value | Notes |
|---|---|---|
| `vllm:time_to_first_token_seconds` p95 | **79 ms** | L4 prefill on an 8B model, short prompts |
| `sum(rate(vllm:generation_tokens_total[1m]))` | **~119 tok/s** | aggregate output throughput, steady state |
| per-stream decode (`time_per_output_token`) | **~15 tok/s** | single-sequence decode rate |
| `vllm:num_requests_running` | **8** | all 8 VUs in-flight (continuous batching) |
| `vllm:num_requests_waiting` | **0** | no queue — the GPU kept up at this concurrency |
| `vllm:gpu_cache_usage_perc` | **~0.02%** | tiny — short sequences, KV cache barely touched |

The run-average (k6, ~106 tok/s) is lower than the steady-state aggregate
(Prometheus, ~119 tok/s) because k6's figure includes the ramp-up/down where
fewer VUs are active. The steady-state number is the representative one.

---

## Reading the numbers

- **~15 tok/s per stream on an L4 is expected and bandwidth-bound.** L4 has
  ~300 GB/s memory bandwidth; decoding an 8B bf16 model (~16 GB of weights)
  re-reads the weights once per token, so the ceiling is ~300/16 ≈ **18.5 tok/s**
  single-stream — and 15 observed sits just under it. (The A10G failover drill
  saw ~29 tok/s per stream; A10G has ~2× the bandwidth — the two drills are
  physically consistent.)
- **Aggregate throughput is concurrency-bound, not a fixed number.** At 8
  concurrent we measured ~119 tok/s aggregate with **zero queue depth** — meaning
  the L4 had headroom and aggregate would keep climbing with more concurrent
  sequences (that's what continuous batching with `max-num-seqs=64` buys). The
  earlier informal "~190 tok/s" was a higher-concurrency observation; this run
  pins down a precise point on that curve.
- **Per-request latency (~8.3s median) is per-stream-rate × tokens**: 128 tokens
  ÷ ~15 tok/s ≈ 8.5s. Consistent.

## What this proves

1. **The serving path is healthy under sustained concurrent load** — 215/215
   success, no errors, no queue, no pod restarts.
2. **The auth boundary holds under load** — every one of the 215 requests
   carried the master key and was accepted; unauthenticated calls 401 (see the
   auth check in the validation pass).
3. **The numbers are now hard, not hand-waved** — TTFT p95 79 ms, ~119 tok/s
   aggregate / ~15 tok/s per-stream at 8 concurrent on an L4, with a reproducible
   harness and a stated method.

## How to reproduce

See [`loadtest/README.md`](../loadtest/README.md). In short:

```bash
kubectl create configmap k6-chat -n llm --from-file=k6-chat.js=loadtest/k6-chat.js
KEY=$(kubectl get secret -n llm litellm-provider-keys -o jsonpath='{.data.LITELLM_MASTER_KEY}' | base64 -d)
# run k6 as an in-cluster Job against http://litellm.llm.svc.cluster.local:4000
```
