# External Secrets Operator — Secret Lifecycle

Eliminates the "recreate every secret on every cluster rebuild" toil.

> **Deployed by GitOps** — the ESO *controller* is installed by Terraform; these
> ClusterSecretStore + ExternalSecret CRs are reconciled by Argo CD
> (`gitops/apps/10-eso-config.yaml`, sync-wave 1, before any workload that needs
> the secrets). The `kubectl apply` commands below are the manual/dev path.

## Architecture

```
┌──────────────────────────┐         ┌─────────────────────────┐
│ AWS Secrets Manager      │         │ ESO controller pod      │
│  llmops/hf-token         │ ─reads──┤ (IRSA-authenticated)    │
│  llmops/litellm-keys     │         │  in external-secrets ns │
│  llmops/grafana-admin    │         └────────────┬────────────┘
│  llmops/langfuse-otel    │                      │ creates / refreshes
└──────────────────────────┘                      ▼
            ┌──────────────────────────┬──────────────────────────┐
            ▼                          ▼                          ▼
  ┌────────────────────┐   ┌────────────────────────┐  (observability ns)
  │ k8s Secret, llm ns │   │ k8s Secret, observ. ns │  grafana-admin
  │  hf-token          │   │  grafana-admin         │  langfuse-otel-auth
  │  litellm-keys      │   │  langfuse-otel-auth    │
  └────────────────────┘   └────────────────────────┘
```

Consumers (vLLM, LiteLLM, Grafana, the OTel Collector) read the k8s Secrets the
same way they always have — no awareness that ESO synced them from AWS. Grafana's
admin password in particular is **not** a static value in the Helm values; it's
projected from `llmops/grafana-admin` via `admin.existingSecret`. The
`langfuse-otel` secret is only needed when the optional Langfuse stack is deployed.

## One-time bootstrap — populate AWS Secrets Manager

Run these **once per AWS account**. Values come from 1Password.

```bash
# 1. HuggingFace token (plain string)
aws --profile default --region us-west-2 secretsmanager create-secret \
  --name llmops/hf-token \
  --secret-string 'hf_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx'

# 2. LiteLLM provider keys + gateway master key (JSON — ESO extracts each key).
#    LITELLM_MASTER_KEY is the gateway Bearer token (generate: openssl rand -hex 24,
#    prefixed sk-); the cache proxy authenticates to LiteLLM with it.
aws --profile default --region us-west-2 secretsmanager create-secret \
  --name llmops/litellm-keys \
  --secret-string "{\"ANTHROPIC_API_KEY\":\"sk-ant-...\",\"OPENROUTER_API_KEY\":\"sk-or-...\",\"LITELLM_MASTER_KEY\":\"sk-$(openssl rand -hex 24)\"}"

# 3. Grafana admin (JSON — admin.existingSecret reads these keys)
aws --profile default --region us-west-2 secretsmanager create-secret \
  --name llmops/grafana-admin \
  --secret-string "{\"admin-user\":\"admin\",\"admin-password\":\"$(openssl rand -hex 24)\"}"

# 4. (Optional — only if deploying Langfuse) OTel→Langfuse basic-auth
aws --profile default --region us-west-2 secretsmanager create-secret \
  --name llmops/langfuse-otel \
  --secret-string 'pk_xxx:sk_xxx'
```

Verify:
```bash
aws --profile default --region us-west-2 secretsmanager list-secrets \
  --query 'SecretList[?starts_with(Name,`llmops/`)].Name' --output table
```

## Rotation

To rotate a key, update the value in AWS Secrets Manager:

```bash
aws secretsmanager update-secret \
  --secret-id llmops/hf-token \
  --secret-string 'hf_new_token...'
```

ESO will re-sync within `refreshInterval` (1h by default). Or force immediately:
```bash
kubectl annotate externalsecret -n llm hf-token \
  force-sync=$(date +%s) --overwrite
```

## Apply (every cluster rebuild)

```bash
kubectl apply -f 00-clustersecretstore.yaml
kubectl apply -f 10-externalsecret-hf-token.yaml
kubectl apply -f 20-externalsecret-litellm-keys.yaml
kubectl apply -f 30-externalsecret-langfuse-otel.yaml   # observability ns (optional Langfuse)
kubectl apply -f 40-externalsecret-grafana-admin.yaml   # observability ns
```

## Validation

```bash
# 1. ExternalSecrets reached "SecretSynced" status (=== healthy)
kubectl get externalsecret -A
# NAMESPACE       NAME                    STORE                 STATUS         READY
# llm             hf-token                aws-secrets-manager   SecretSynced   True
# llm             litellm-provider-keys   aws-secrets-manager   SecretSynced   True
# observability   grafana-admin           aws-secrets-manager   SecretSynced   True
# observability   langfuse-otel-auth      aws-secrets-manager   SecretSynced   True   # if deployed

# 2. The underlying k8s Secrets now exist (created by ESO)
kubectl get secrets -n llm
# NAME                    TYPE     DATA   AGE
# hf-token                Opaque   1      5s
# litellm-provider-keys   Opaque   2      5s
```

## Why this beats manual `kubectl create secret`

| Concern | Manual | ESO |
|---------|--------|-----|
| Lost on cluster destroy | ✅ every time | ❌ — re-hydrated automatically |
| Rotation | manual, all-or-nothing | one `aws secretsmanager update-secret` |
| Audit trail | none | CloudTrail logs every GetSecretValue |
| Access control | k8s RBAC only | k8s RBAC + AWS IAM (IRSA-scoped) |
| Backup / restore | none | AWS Secrets Manager handles it |
| Multi-cluster | copy-paste between clusters | same source-of-truth for all clusters |

## IAM scope (least privilege)

The ESO IRSA role can read **only `llmops/*`** secrets:

```json
{
  "Effect": "Allow",
  "Action": ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"],
  "Resource": "arn:aws:secretsmanager:us-west-2:111122223333:secret:llmops/*"
}
```

A compromised ESO controller cannot read other secrets in the account (e.g., RDS master passwords) — boundary enforced by IAM, not k8s.
