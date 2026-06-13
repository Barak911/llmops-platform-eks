# Karpenter Capacity-Resilience Drill — Captured Run

**Date:** 2026-06-10 · **Cluster:** `llmops-sandbox` (EKS 1.35, us-west-2)

Demonstrates the capacity-resilience mechanism: when a GPU pod cannot
be scheduled, Karpenter automatically tries **every instance-type × AZ ×
capacity-type combination** in the pool before giving up — instead of a
single-instance-type node group sitting `Pending` against one exhausted pool.

## Setup

- vLLM pod `Pending` (needs `nvidia.com/gpu: 1`, tolerates the GPU taint).
- Karpenter NodePool `gpu`: families `[g5, g6]`, capacity `[spot, on-demand]`,
  zones `[us-west-2a, us-west-2b]`, 1-GPU cap.
- Account G/VT vCPU quota in us-west-2 = **0** (increase requested) — a hard
  AWS wall Karpenter cannot route around. This drill shows it exhausting every
  *other* option first.

## What Karpenter did (controller logs, trimmed)

```
found provisionable pod(s)                       Pods: llm/vllm-...
computed new nodeclaim(s) to fit pod(s)          nodeclaims: 1
created nodeclaim  gpu-4hx9l
    instance-types: "g5.16xlarge, g5.2xlarge, g5.4xlarge, g5.8xlarge,
                     g6.16xlarge and 3 other(s)"     ← whole pool considered
failed launching nodeclaim  gpu-4hx9l
    aws-error-code: UnfulfillableCapacity
    VcpuLimitExceeded: ... current vCPU limit of 0 ...   ← on-demand path
deleted nodeclaim  gpu-4hx9l
created nodeclaim  gpu-lkn2d
    instance-types: "g5.16xlarge, g5.8xlarge, g6.16xlarge, g6.8xlarge"  ← retried, narrower
failed launching nodeclaim  gpu-lkn2d
    MaxSpotInstanceCountExceeded ...                     ← spot path
deleted nodeclaim  gpu-lkn2d
could not schedule pod
    no instance type has enough resources, requirements=... g5 g6 ...
    on-demand spot ... us-west-2a us-west-2b
```

## What this proves

| Behavior | Old (single-type managed node group) | New (Karpenter pool) |
|----------|--------------------------------------|----------------------|
| Instance types tried | 1 | **8+** (g5.2xl/4xl/8xl/16xl, g6.*) |
| AZs tried | the node group's | **both** us-west-2a + us-west-2b |
| Capacity types tried | on-demand only | **spot, then on-demand** |
| Behavior when a pool is empty | pod `Pending` forever, silent | tries the next combination, logs each attempt, recomputes |

The only failure left was the account quota of **0** — which no autoscaler can
work around; it needs an AWS limit-increase. Every capacity pool Karpenter
*could* try, it tried.

## Graceful degradation, simultaneously

Throughout the drill, the LiteLLM gateway stayed **Healthy** and kept serving by
failing over to Anthropic / OpenRouter. So even with zero local GPU capacity,
the platform has no outage — local inference is unavailable, hosted inference
covers it. *GPU capacity loss is a degradation, not a downtime.*

## After the quota was raised (validated)

Once the G/VT vCPU limit was increased, a `Pending` GPU pod caused Karpenter to
launch an on-demand **g6.2xlarge (L4)** in ~60s; vLLM scheduled, pulled the
model, and served Llama 3.1 8B at **~190 tok/s aggregate** under concurrent load
(see the LLM dashboard in the [README](../README.md)). The node scales back to
zero ~1 min after the pod leaves (`consolidationPolicy: WhenEmpty`, `consolidateAfter:
1m`). `WhenEmpty` rather than `WhenEmptyOrUnderutilized` is deliberate: with the
single actively-serving node, underutilized-consolidation kept trying to replace
it with a cheaper spot GPU, and with spot GPU quota at 0 those launches failed
`UnfulfillableCapacity` and churned nodeclaims every interval — so the node is
reclaimed only once it is genuinely empty (after vLLM scales to zero).

## Reproduce

```bash
kubectl logs -n karpenter -l app.kubernetes.io/name=karpenter -f \
  | grep -iE "provisionable|nodeclaim|capacity|vcpu|schedule"
# then create any pod requesting nvidia.com/gpu with the gpu toleration
```
