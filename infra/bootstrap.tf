# GitOps bootstrap — runs as part of `terraform apply`, so the entire platform
# comes up with a single command and zero manual kubectl.
#
# Argo CD can't bootstrap itself here because of a git-credential chicken-and-egg:
# Argo needs the repo credential to read the repo, but that credential is
# materialized by ESO from objects that live *in* the repo. Terraform breaks the
# cycle by creating the three bootstrap objects after ESO + Argo CD are installed:
#   1. the aws-secrets-manager ClusterSecretStore
#   2. the ExternalSecret that materializes Argo CD's read-only repo deploy key
#   3. the root app-of-apps Application, which reconciles everything else from git
#
# Applied as raw YAML (not Helm templates) so ESO's own `{{ }}` templating inside
# the ExternalSecret is preserved.
resource "null_resource" "gitops_bootstrap" {
  depends_on = [helm_release.argocd, helm_release.external_secrets]

  # Re-run if any bootstrap manifest changes.
  triggers = {
    clustersecretstore = filesha256("${path.module}/../k8s/eso/00-clustersecretstore.yaml")
    argocd_repo_secret = filesha256("${path.module}/../gitops/bootstrap/argocd-repo-externalsecret.yaml")
    root_app           = filesha256("${path.module}/../gitops/bootstrap/root-app.yaml")
  }

  provisioner "local-exec" {
    interpreter = ["/bin/bash", "-c"]
    command     = <<-EOT
      set -euo pipefail
      aws --profile ${var.aws_profile} eks update-kubeconfig --region ${var.region} --name ${module.eks.cluster_name}

      # 1. ClusterSecretStore — wait until ESO marks it Ready before relying on it.
      kubectl apply -f ${path.module}/../k8s/eso/00-clustersecretstore.yaml
      kubectl wait --for=condition=Ready clustersecretstore/aws-secrets-manager --timeout=180s

      # 2. Argo CD repo-credential ExternalSecret — wait for the deploy key to materialize.
      kubectl apply -f ${path.module}/../gitops/bootstrap/argocd-repo-externalsecret.yaml
      kubectl wait --for=condition=Ready externalsecret/argocd-repo-llmops -n argocd --timeout=120s

      # 3. Root app-of-apps — Argo CD reconciles the rest of the platform from git.
      kubectl apply -f ${path.module}/../gitops/bootstrap/root-app.yaml
    EOT
  }
}
