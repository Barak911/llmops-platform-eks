# Bring-up Automation & Resilience

How the platform brings itself up with one command, and how it stays available
when AWS GPU resources aren't.

---

## Bring-up: the ordering problem GitOps solves

After `terraform apply` provisions the cluster, the workloads have a strict,
dependency-driven apply order. Applied by hand that's ~16 ordered `kubectl` /
`helm` steps, most of them order-sensitive, with the ordering living in nobody's
documentation:

| This must come up… | …only after |
|---|---|
| ESO `ClusterSecretStore` + `ExternalSecrets` | the `llm` / `observability` namespaces exist and the ESO controller is Running |
| Secrets materialized (`SecretSynced`) | the `ExternalSecrets` are applied |
| vLLM / LiteLLM | their secrets exist (`hf-token`, provider keys) |
| ServiceMonitors + Grafana dashboards | the Prometheus Operator CRDs are installed |
| OTel Collector | the `langfuse-otel-auth` secret exists |

Apply ESO before its namespace and the `ExternalSecrets` fail; apply the
ServiceMonitors before kube-prometheus-stack and the apply errors on a missing
CRD. This is exactly the class of fragility GitOps removes.

## Bring-up: Argo CD app-of-apps

Terraform installs the cluster and controllers (EKS, ESO, cluster-autoscaler,
NVIDIA device plugin, **Argo CD**). A single root `Application`
([`gitops/bootstrap/root-app.yaml`](../gitops/bootstrap/root-app.yaml)) then
reconciles every component from git in dependency order, encoded as Argo
**sync-waves**:

```
wave 0  namespaces (llm, observability)
wave 1  ESO ClusterSecretStore + ExternalSecrets → secrets materialize
        Karpenter NodePool
wave 2  vLLM, LiteLLM                             → wait for wave-1 secrets
wave 3  kube-prometheus-stack (Helm)              → Prometheus Operator CRDs land
wave 4  ServiceMonitors, Grafana dashboards, OTel → depend on wave-3 CRDs
```

Bring-up is a single **`terraform apply`** — no manual `kubectl`. Terraform
installs the cluster and controllers, then runs the GitOps bootstrap
([`infra/bootstrap.tf`](../infra/bootstrap.tf)): it applies the
`aws-secrets-manager` ClusterSecretStore, the ExternalSecret that materializes
Argo CD's read-only repo deploy key, and the root `Application` — the three
objects Argo CD can't create for itself because it needs the repo credential to
read the repo that defines it (a git-credential chicken-and-egg). From there Argo
reconciles to Synced + Healthy. The ordering that was tribal knowledge is now
declarative (`argocd.argoproj.io/sync-wave` annotations), drift is detected and
self-healed, and **disaster recovery is identical to a routine deploy** — tear
the cluster down, re-run `terraform apply`, and Argo rebuilds it from git.

**Why GitOps over an imperative `bootstrap.sh`?** A script with
`kubectl wait --for=condition=…` between waves is faster to write, but it's
imperative: no drift detection, no reconciliation, no self-heal. Argo CD solves
the ordering *and* keeps the cluster converged to git — the standard production
approach.

---

## Resilience to AWS GPU availability

GPU capacity on AWS is not guaranteed, and "no GPU" comes in two distinct
classes with different remedies:

| Class | AWS signal | What it means | Remedy |
|---|---|---|---|
| **Capacity exhaustion** | `OutOfResource`, `MaxSpotInstanceCountExceeded` | a specific instance-type × AZ × capacity-type has no spare GPUs right now | an autoscaler that tries other combinations |
| **Account quota** | `VcpuLimitExceeded — limit of 0` | the account is not permitted to launch *any* G/VT instance | an AWS limit-increase request — no autoscaler can bypass it |

The platform handles these across three layers:

**1. Capacity resilience — Karpenter.** The GPU NodePool
([`k8s/karpenter/`](../k8s/karpenter/)) spans instance families `[g5, g6]` ×
zones `[us-west-2a, us-west-2b]` × capacity `[spot, on-demand]`. When a GPU pod
is `Pending`, Karpenter works through the combinations until one has capacity,
instead of a single-instance-type node group sitting `Pending` against one
exhausted pool. Captured behavior: [`karpenter-resilience-drill.md`](karpenter-resilience-drill.md).

**2. Graceful degradation — LiteLLM.** When no local GPU is available, the
gateway transparently fails over to hosted providers (Anthropic, then
OpenRouter). Losing local GPU capacity is a *degradation, not an outage*, and a
Grafana panel surfaces when traffic is being served from the fallback. Captured
behavior: [`failover-drill.md`](failover-drill.md).

**3. The quota wall.** An account quota of 0 is a hard AWS gate no autoscaler can
route around — it needs a limit-increase request. A pre-flight check (verify the
G/VT vCPU quota is > 0 before relying on GPU scheduling) catches it early instead
of after a multi-minute silent `Pending`.

Together, capacity exhaustion is handled automatically by Karpenter, a quota wall
degrades gracefully to hosted inference while the increase is pending, and "no
local GPU" is treated as a routine, observable state rather than an incident.
