# LLMOps Platform on EKS

[![CI](https://github.com/Barak911/llmops-platform-eks/actions/workflows/ci.yml/badge.svg)](https://github.com/Barak911/llmops-platform-eks/actions/workflows/ci.yml)
[![LLM Evaluations](https://github.com/Barak911/llmops-platform-eks/actions/workflows/evals.yml/badge.svg)](https://github.com/Barak911/llmops-platform-eks/actions/workflows/evals.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

A GitOps-managed platform that serves an open-source LLM on a GPU, fronts it
with a resilient multi-provider gateway, and wraps the whole thing in the
observability, secrets, and capacity-management discipline you'd expect in
production.

> **Stack at a glance:** Terraform · EKS 1.35 · Argo CD (GitOps) · Karpenter ·
> External Secrets Operator · vLLM (Llama 3.1 8B) · LiteLLM · Prometheus/Grafana
> · OpenTelemetry · Langfuse · Redis · GitHub Actions

---

## Capabilities

- **GitOps end-to-end** — a single `terraform apply` brings up the entire platform: Terraform installs the cluster and runs the GitOps bootstrap, then Argo CD reconciles ~10 components from git in dependency order. No manual `kubectl`. Disaster recovery *is* a routine deploy.
- **Infrastructure as code** — EKS, VPC, IAM (IRSA + Pod Identity), Karpenter, addons, cost guards, all in Terraform with remote state + locking.
- **Capacity resilience** — Karpenter provisions GPU nodes just-in-time from a multi-instance-type / multi-AZ / spot+on-demand pool; if a pool is exhausted it tries the next combination instead of hanging.
- **Graceful degradation** — when no local GPU is available, the LiteLLM gateway transparently fails over to hosted providers. GPU capacity loss is a *degradation, not an outage*.
- **Zero static secrets** — every credential (including Argo CD's git deploy key) is sourced from AWS Secrets Manager via External Secrets Operator. Nothing sensitive in git or in the cluster image.
- **Real observability** — vLLM + LiteLLM metrics in Prometheus/Grafana, OTLP traces to Langfuse, with LLM-native panels (TTFT, tokens/sec, KV-cache, per-provider spend).
- **Quality gates** — a Promptfoo eval suite blocks PRs on behavioral regression against a reference provider; the same suite runs through the gateway → vLLM against a live cluster (GitHub Actions).
- **Cost discipline** — GPU scales to zero when idle; AWS Budgets alerting; one-command teardown to ~$0.

---

## Architecture

**AWS infrastructure (Terraform-provisioned)**
![AWS infrastructure](docs/diagrams/01-aws-infrastructure.png)

**Kubernetes topology** — Argo CD reconciles from git, Karpenter provisions GPU, ESO syncs secrets
![Kubernetes topology](docs/diagrams/02-kubernetes-topology.png)

**Request flow & observability** — cache → gateway → primary, with graceful fallback
![Request flow](docs/diagrams/03-llmops-request-flow.png)

**GitOps delivery** — Argo CD app-of-apps, sync-wave ordering
![GitOps delivery](docs/diagrams/04-gitops-delivery.png)

---

## See it running

**Argo CD — every platform component reconciled from git** (app-of-apps; all Applications Healthy/Synced):

![Argo CD applications](docs/screenshots/argocd-app-of-apps.png)

**Argo CD — app-of-apps tree** — one root Application fanning out to each component in sync-wave order:

![Argo CD app-of-apps tree](docs/screenshots/argocd-resource-tree.png)

**Argo CD — drilling into the semantic-cache app** — live resource tree down to pods (proxy, Redis Stack, dashboard):

![Argo CD semantic-cache](docs/screenshots/argocd-semantic-cache.png)

**Grafana — cluster observability** (kube-prometheus-stack, live data across all namespaces):

![Grafana cluster resources](docs/screenshots/grafana-cluster-resources.jpg)

**Grafana — LLM dashboard** (vLLM serving Llama 3.1 8B under load): aggregate output throughput, TTFT, KV-cache utilization, concurrency, per-deployment success/fallback, and per-model spend. This capture is from a k6 load test — the TTFT spikes and the climb in Claude's request rate and spend are the gateway failing over from the saturated GPU to the hosted fallback, then recovering. The dashboard is defined as code in [`k8s/observability/20-grafana-dashboard-llm.yaml`](k8s/observability/20-grafana-dashboard-llm.yaml).

![Grafana LLM dashboard](docs/screenshots/grafana-llm-dashboard.png)

---

## How bring-up works (GitOps)

The platform's ~16 manual, order-sensitive `kubectl`/`helm` steps were collapsed
into **one command** — Terraform installs the cluster *and* runs the GitOps
bootstrap, so there is no manual `kubectl`. (The full rationale is in
[`docs/bring-up-and-resilience.md`](docs/bring-up-and-resilience.md).)

```bash
# One-time per AWS account: seed Secrets Manager + the tfstate backend
aws secretsmanager create-secret --name llmops/hf-token       --secret-string 'hf_...'
aws secretsmanager create-secret --name llmops/litellm-keys   --secret-string '{"ANTHROPIC_API_KEY":"sk-ant-...","OPENROUTER_API_KEY":"sk-or-..."}'
cd infra && make bootstrap

# Every cluster rebuild — one command brings the whole platform up:
make apply        # EKS + Argo CD + ESO + Karpenter + addons, then Terraform applies
                  # the GitOps bootstrap (ClusterSecretStore + Argo repo key + root
                  # app-of-apps). Argo reconciles the rest from git. (~15-20 min)

# walk away, then watch it converge:
make kubeconfig && kubectl -n argocd get applications -w
```

Sync-wave ordering (what used to be tribal knowledge, now declarative):

| Wave | Component | Depends on |
|------|-----------|------------|
| 0 | namespaces | — |
| 1 | ESO config (ClusterSecretStore + ExternalSecrets), Karpenter NodePool | namespaces, ESO controller |
| 2 | vLLM, LiteLLM, semantic-cache proxy + Redis Stack | secrets from wave 1 |
| 3 | kube-prometheus-stack (Helm) | namespaces |
| 4 | ServiceMonitors, Grafana dashboards, OTel Collector | Prometheus Operator CRDs from wave 3 |

Details: [`gitops/README.md`](gitops/README.md).

---

## Resilience & cost

**Capacity resilience (Karpenter).** The GPU is no longer a single-instance-type
node group that sits `Pending` when one capacity pool is empty. Karpenter draws
from `{g5, g6} × {us-west-2a, us-west-2b} × {spot, on-demand}` and tries
combinations until one has capacity. A captured drill
([`docs/karpenter-resilience-drill.md`](docs/karpenter-resilience-drill.md)) shows
Karpenter attempting 8+ instance-type/AZ/capacity combinations for a pending pod
before hitting the only wall it can't route around — the account quota.

> Autoscaler split: the `t3.medium` **system** pool is a managed node group
> (min 2 / max 3) with **Cluster Autoscaler** as a headroom safety-valve — it adds
> the 3rd node only if platform pods can't schedule on 2, and in practice 2 suffice.
> **Karpenter** owns the **GPU** pool, where just-in-time, heterogeneous, spot-aware
> provisioning actually pays off. (Karpenter could manage both; the split keeps the
> always-on control plane on a boring fixed pool and reserves JIT for the costly GPUs.)

**Graceful degradation (LiteLLM).** A captured failover drill
([`docs/failover-drill.md`](docs/failover-drill.md)) scales vLLM to zero and shows
the same client request transparently served by Anthropic Claude Haiku — TTFT,
latency, and per-provider spend all captured. No GPU ≠ no service.

**Cost guards.** GPU scales to zero ~1 min after the last GPU pod exits; AWS
Budgets alerts at 50/80/100% of a $30/month cap; `make destroy` returns to ~$0
(only the tfstate bucket + lock table remain — pennies/month).

| Component | $/hr (us-west-2, on-demand) | Runs |
|-----------|------------------------------|------|
| EKS control plane | $0.10 | while cluster is up |
| 2 × t3.medium (system) | $0.083 | while cluster is up |
| NAT gateway | $0.045 + data | while cluster is up |
| g6.2xlarge GPU (L4) | $0.98 (spot ≈ $0.39 when available) | **only while a GPU pod runs** — scale-to-zero |
| Idle platform (no GPU) | **≈ $0.23/hr ≈ $5.50/day** | — |
| Destroyed | ≈ $0 (tfstate bucket + lock table: pennies/month) | — |

---

## Stack

| Layer | Tool / Version | Notes |
|-------|----------------|-------|
| IaC | Terraform 1.7+ | provider-locked; S3 + DynamoDB remote state |
| Orchestration | Amazon EKS **1.35** | verified current via `aws eks describe-cluster-versions` |
| GitOps | **Argo CD v3.4.3** (chart 9.5.20) | app-of-apps, sync-waves, ServerSideDiff; verified current |
| Compute autoscaling | **Karpenter v1.12.1** | JIT GPU provisioning, multi-type/AZ/spot+on-demand |
| System nodes | `t3.medium` × 2 | Argo, gateway, observability, controllers |
| GPU nodes | `g5`/`g6` (A10G/L4, 24 GB) | Karpenter-provisioned, scale-to-zero, 100 GB gp3 root |
| Storage | EBS CSI driver + default `gp3` StorageClass | required since EKS ≥1.23; encrypted |
| Secrets | External Secrets Operator + AWS Secrets Manager | IRSA-scoped, least-privilege; even Argo's git key |
| Inference | vLLM 0.7.3, Llama 3.1 8B Instruct (bf16) | prefix caching, 8K context |
| Gateway | LiteLLM | vLLM → Anthropic → OpenRouter failover; Prom + OTel callbacks |
| Metrics | kube-prometheus-stack 65.5.0 | ServiceMonitors + custom LLM dashboard |
| Traces | OTel Collector contrib 0.152.1 → Langfuse v3 | OTLP receivers, batch/memory/filter processors |
| Cache | semantic-cache proxy (FastAPI) + Redis Stack | per-tenant scoped, HNSW vector lookup |
| CI quality gate | Promptfoo + GitHub Actions | 15 evals across 5 categories; PR-blocking |

## Components

```
Core platform
  EKS + IRSA + cost guards
  EBS CSI + gp3 default StorageClass + 100 GB GPU disk
  External Secrets Operator + AWS Secrets Manager
  vLLM serving Llama 3.1 8B
  LiteLLM gateway + multi-provider failover
  Prometheus + Grafana + OTel + Langfuse
Application layer
  Semantic cache proxy (per-tenant) + real-Redis integration tests
  Promptfoo CI eval pipeline
  GraphRAG architectural blueprint
Platform hardening
  Argo CD GitOps app-of-apps  ── one-command bring-up
  Karpenter GPU capacity resilience
```

## Repo layout

```
├── infra/                       # Terraform: VPC, EKS, IAM, Karpenter, Argo CD, ESO, addons, budgets
├── gitops/                      # Argo CD app-of-apps (root + per-component Applications, sync-waves)
│   ├── bootstrap/               #   root-app.yaml + Argo git-credential ExternalSecret
│   ├── apps/                    #   one Application per component
│   └── namespaces/              #   centrally-owned namespaces
├── k8s/
│   ├── eso/                     # ClusterSecretStore + ExternalSecrets
│   ├── karpenter/               # EC2NodeClass + GPU NodePool
│   ├── vllm/                    # vLLM inference server
│   ├── litellm/                 # LiteLLM gateway + failover config
│   ├── observability/           # Prometheus + Grafana + OTel + dashboards
│   └── semantic-cache/          # semantic cache deploy manifests
├── services/semantic-cache-proxy/   # FastAPI cache proxy (Python) + tests
├── evals/                       # Promptfoo eval suite
├── .github/workflows/          # CI: terraform+pytest (ci), PR-blocking evals, proxy image build
└── docs/                        # diagrams, screenshots, drills, blueprints
```

## Validation & drills

Real captured runs, not hypotheticals:

- [`docs/failover-drill.md`](docs/failover-drill.md) — gateway fails over vLLM → Anthropic, with TTFT/latency/spend numbers
- [`docs/karpenter-resilience-drill.md`](docs/karpenter-resilience-drill.md) — Karpenter trying every capacity pool against a quota wall
- [`docs/load-test-drill.md`](docs/load-test-drill.md) — captured k6 run: TTFT p95, aggregate vs per-stream throughput, latency under concurrency
- [`docs/graphrag-blueprint.md`](docs/graphrag-blueprint.md) — multi-tenant GraphRAG design with trust boundaries

## What this doesn't cover

This is a sandbox focused on GitOps delivery, GPU capacity resilience, and
LLM-native observability. Known simplifications and deliberate scope cuts — and
what a production deployment would add:

**Serving & inference**
- **Streaming end-to-end** — the cache proxy rejects `stream: true`; vLLM and LiteLLM support it, the proxy is the gap.
- **Quantization & inference optimization** — bf16 on an L4 is memory-bandwidth bound (a captured run measured ~15 tok/s single-stream, ~119 tok/s aggregate at 8 concurrent with zero queue depth — see [`docs/load-test-drill.md`](docs/load-test-drill.md)); FP8/INT4 would roughly double per-stream throughput. No chunked prefill or speculative decoding.
- **Multi-model / multi-replica serving** — one model, one GPU, one vLLM replica; no HPA/KEDA on LLM signals (queue depth, KV-cache pressure), no model registry, no A/B or canary routing, no batch-inference path. Fine-tuning is entirely out of scope.
- **Cross-replica cache coordination** — the cache proxy's single-flight miss-coalescing is in-process (per pod); with 2 replicas, up to one upstream call per replica can still race on the same miss. A distributed Redis lock would close that; the proxy runs 2 replicas for availability and treats single-flight as a best-effort guard.

**Operations & reliability**
- **On-call & SLOs** — PrometheusRules (fallback-rate, TTFT p95, Pending GPU pod, KV-cache, vLLM-down) route through Alertmanager to a real webhook receiver (an in-cluster sink that logs each alert, proving the path end-to-end); production swaps that for PagerDuty/Slack. No SLO error budgets, and the rule thresholds aren't yet tied to a measured SLO.
- **Backup/DR for state** — disaster recovery is rebuild-from-git, which restores config but not Prometheus/Langfuse history; no Velero or volume snapshots.
- **Progressive delivery & upgrades** — no Argo Rollouts/canary, no documented EKS/chart upgrade runbook.
- **Load-testing depth** — there's a captured k6 benchmark ([`docs/load-test-drill.md`](docs/load-test-drill.md)), but only one concurrency point; no full throughput-vs-concurrency sweep or latency SLO regression gate.

**Security & tenancy**
- **Network policy & TLS** — NetworkPolicies are in force (VPC CNI controller enabled): a default-deny baseline in the `llm` namespace plus targeted allows that lock the unauthenticated internal services (vLLM, Redis) to just their legitimate callers. Still missing: in-cluster mTLS/TLS (traffic is plain HTTP), Pod-to-Pod encryption, and an authenticated Ingress for LiteLLM/Argo/Grafana (reached by port-forward today).
- **Pod hardening** — workloads run with `securityContext` (non-root where the image supports it, dropped capabilities, seccomp `RuntimeDefault`), but not full `readOnlyRootFilesystem` everywhere, no Pod Security Standards admission, and no image scanning/signing.
- **AuthN/Z & tenant enforcement** — LiteLLM requires a `master_key` (the proxy authenticates with it; unauthenticated calls 401), but per-tenant **virtual keys** with budgets/rate-limits/quotas need a Postgres `DATABASE_URL` this sandbox doesn't run. Tenant identity in the cache is still a client-supplied header (the GraphRAG blueprint specifies the JWT-derived fix).
- **Guardrails in the serving path** — no input/output moderation or PII redaction (prompts can reach OTel span attributes).

**Platform breadth**
- **Single environment, single region** — no dev/staging/prod separation in Terraform or GitOps.
- **Infra CI** — CI runs the eval gate, `terraform fmt/validate`, `tflint`, a Trivy IaC policy scan, and a Terraform↔manifest consistency check; a real `terraform plan` on PR still needs an OIDC role to assume in AWS (deferred).
- **Cost observability** — AWS Budgets alerts only; no Kubecost/OpenCost per-workload attribution.
