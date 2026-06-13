# GitOps Bring-up (Argo CD app-of-apps)

This directory turns the platform's ~16 manual, order-sensitive bring-up steps
(see [`../docs/bring-up-and-resilience.md`](../docs/bring-up-and-resilience.md))
into **one command**. Argo CD — installed by Terraform — reconciles the entire
platform from git, in dependency order.

## How bring-up works now

```bash
# One command. Terraform provisions the cluster, installs Argo CD / ESO / addons,
# then runs the GitOps bootstrap (infra/bootstrap.tf) — no manual kubectl.
cd infra && make apply

# Walk away, then watch Argo CD reconcile everything to Synced + Healthy:
make kubeconfig && kubectl -n argocd get applications -w
```

The bootstrap that Terraform runs ([`infra/bootstrap.tf`](../infra/bootstrap.tf))
applies three objects Argo CD can't create for itself — the ClusterSecretStore,
the ExternalSecret holding Argo's repo deploy key, and the root `Application` —
breaking the git-credential chicken-and-egg.

## Structure

```
gitops/
├── bootstrap/
│   └── root-app.yaml          app-of-apps root (applied by infra/bootstrap.tf)
├── apps/                       one Argo Application per component
│   ├── 00-namespaces.yaml      wave 0
│   ├── 10-eso-config.yaml      wave 1  ClusterSecretStore + ExternalSecrets
│   ├── 05-karpenter.yaml       wave 1  GPU NodePool + EC2NodeClass
│   ├── 20-vllm.yaml            wave 2  inference
│   ├── 21-litellm.yaml         wave 2  gateway
│   ├── 50-semantic-cache.yaml  wave 2  cache proxy + Redis Stack
│   ├── 30-kube-prometheus-stack.yaml  wave 3  Helm (Prometheus, Grafana, CRDs)
│   └── 40-observability-config.yaml   wave 4  ServiceMonitors, dashboards, OTel
└── namespaces/
    └── namespaces.yaml         llm + observability (owned centrally)
```

## Sync waves = the ordering that used to be tribal knowledge

The fragile manual ordering is now declarative and enforced by Argo CD:

| Wave | Component | Depends on |
|------|-----------|------------|
| 0 | namespaces | — |
| 1 | ESO config (ClusterSecretStore + ExternalSecrets), Karpenter NodePool | namespaces, ESO controller (Terraform) |
| 2 | vLLM, LiteLLM, semantic-cache (+ Redis Stack) | secrets from wave 1 |
| 3 | kube-prometheus-stack (Helm) | namespaces |
| 4 | ServiceMonitors, Grafana dashboards, OTel Collector | Prometheus Operator CRDs from wave 3 |

If you get the order wrong by hand, ExternalSecrets fail or ServiceMonitors error
on a missing CRD. Argo CD waits for each wave to be Healthy before starting the next.

The result, live — every Application reconciled from git:

![Argo CD applications](../docs/screenshots/argocd-app-of-apps.png)

## Why this matters

- **One command, not sixteen.** Bring-up is `terraform apply` + one `kubectl apply`.
- **Drift detection + self-heal.** `selfHeal: true` means manual `kubectl edit`s are
  reverted to match git. The repo is the source of truth.
- **Disaster recovery = routine deploy.** Tear the cluster down, re-run the two
  commands, and Argo rebuilds the whole platform from git — the standard
  production GitOps discipline applied to the LLM platform.

## What's under Argo — and what isn't

The app-of-apps reconciles every core component, including the **OTel Collector**
and the **semantic-cache proxy** (a wave-2 Application). The proxy's only external
dependency is its container image, which the `build-proxy` GitHub Actions workflow
builds and pushes to `ghcr.io/barak911/semantic-cache-proxy`; the Application just
references the tag.

**Langfuse is intentionally left out of the app-of-apps.** It's an optional,
stretch Helm install (`k8s/observability/60-langfuse-values.yaml`) whose crypto
material and sub-chart passwords are seeded out-of-band via `openssl rand` into two
Secrets that aren't in git. The OTel Collector exports to it *if* it's present, but
the platform's observability (Prometheus, Grafana, traces in the Collector) stands
without it. Adding it later is just another Application — that's the point of the
pattern.

## Configuration coupling (Terraform ↔ manifests)

Argo CD applies raw manifests and cannot read Terraform outputs, so two values —
the **cluster name** and the **region** — necessarily appear in both `infra/`
and the static manifests:

| Value | Source of truth | Also hardcoded in |
|-------|-----------------|-------------------|
| `cluster_name` | `infra/variables.tf` | `k8s/karpenter/ec2nodeclass-gpu.yaml` (node role + `karpenter.sh/discovery` tag) |
| `region` | `infra/variables.tf` | `k8s/eso/00-clustersecretstore.yaml`; `k8s/karpenter/nodepool-gpu.yaml` (AZs) |

Rather than template them (kustomize/Helm — a heavier change for two values), the
coupling is **enforced in CI**: [`scripts/check-gitops-config-coupling.sh`](../scripts/check-gitops-config-coupling.sh)
fails the build if the manifests drift from `variables.tf`. Change them together.
