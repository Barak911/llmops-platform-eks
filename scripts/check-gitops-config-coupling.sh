#!/usr/bin/env bash
# Guard the coupling between Terraform variables and the static GitOps manifests
# that hardcode the same values.
#
# Argo CD applies raw manifests from git and cannot read Terraform outputs, so a
# few values (the cluster name, the region) necessarily appear in BOTH places:
#   infra/variables.tf            (the source of truth)
#   k8s/karpenter/*.yaml          (discovery tag, node role, AZs)
#   k8s/eso/00-clustersecretstore.yaml  (region)
#
# If someone changes cluster_name or region in Terraform without updating the
# manifests, the cluster silently breaks (Karpenter can't discover its subnets,
# ESO can't reach Secrets Manager). This check fails CI in that case — turning a
# documented footgun into an enforced invariant. Run it locally too:
#   bash scripts/check-gitops-config-coupling.sh
set -euo pipefail
cd "$(dirname "$0")/.."

extract_default() { # variable_name
  grep -A3 "variable \"$1\"" infra/variables.tf \
    | grep -m1 'default' | grep -oE '"[^"]+"' | tr -d '"'
}

cluster_name=$(extract_default cluster_name)
region=$(extract_default region)
echo "Terraform source of truth: cluster_name=${cluster_name} region=${region}"

fail=0
require() { # file  literal  description
  if ! grep -qF "$2" "$1"; then
    echo "  MISMATCH: $3"
    echo "    expected literal: $2"
    echo "    in file:          $1"
    fail=1
  fi
}

require k8s/karpenter/ec2nodeclass-gpu.yaml "karpenter.sh/discovery: ${cluster_name}" "Karpenter discovery tag must equal cluster_name"
require k8s/karpenter/ec2nodeclass-gpu.yaml "role: karpenter-${cluster_name}" "EC2NodeClass node role must be karpenter-<cluster_name>"
require k8s/eso/00-clustersecretstore.yaml "region: ${region}" "ClusterSecretStore region must equal region"
require k8s/karpenter/nodepool-gpu.yaml "\"${region}a\", \"${region}b\"" "NodePool AZs must be <region>a/<region>b"

if [ "$fail" -ne 0 ]; then
  echo ""
  echo "Static GitOps manifests have drifted from infra/variables.tf."
  echo "Update both together (or template them) and re-run."
  exit 1
fi
echo "OK: GitOps manifests match Terraform variables."
