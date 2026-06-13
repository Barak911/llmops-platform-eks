provider "kubernetes" {
  host                   = module.eks.cluster_endpoint
  cluster_ca_certificate = base64decode(module.eks.cluster_certificate_authority_data)

  # exec-based auth refreshes the token on every API call.
  # Avoids the 15-min token-expiry trap that breaks Helm provisioning when the
  # control plane creation takes longer than the cached token's lifetime.
  exec {
    api_version = "client.authentication.k8s.io/v1beta1"
    command     = "aws"
    args        = ["--profile", var.aws_profile, "--region", var.region, "eks", "get-token", "--cluster-name", module.eks.cluster_name]
  }
}

provider "helm" {
  kubernetes {
    host                   = module.eks.cluster_endpoint
    cluster_ca_certificate = base64decode(module.eks.cluster_certificate_authority_data)

    exec {
      api_version = "client.authentication.k8s.io/v1beta1"
      command     = "aws"
      args        = ["--profile", var.aws_profile, "--region", var.region, "eks", "get-token", "--cluster-name", module.eks.cluster_name]
    }
  }
}

resource "helm_release" "argocd" {
  name       = "argocd"
  repository = "https://argoproj.github.io/argo-helm"
  chart      = "argo-cd"
  version    = "9.5.20" # Argo CD v3.4.x — current. v2.13 was a major version
  # behind EKS 1.35 and its bundled K8s schema lacked Deployment.status.terminatingReplicas
  # (added in k8s 1.33), which broke diff calculation. Verified latest via
  # `helm search repo argo/argo-cd --versions` against the live chart repo.
  namespace        = "argocd"
  create_namespace = true

  # Sandbox-sized; ClusterIP + insecure so `kubectl port-forward` over HTTP works
  # without wrestling TLS. In production this would be an Ingress/ALB + real certs.
  set {
    name  = "configs.params.server\\.insecure"
    value = "true"
  }

  # ServerSideDiff: have the API server compute diffs (dry-run apply) instead of
  # Argo's vendored Kubernetes OpenAPI schema. Required on EKS >=1.33, whose
  # Deployments carry .status.terminatingReplicas — a field Argo CD 2.13's
  # bundled schema doesn't know, which otherwise breaks diff calculation.
  set {
    name  = "configs.params.controller\\.diff\\.server\\.side"
    value = "true"
  }
  set {
    name  = "server.service.type"
    value = "ClusterIP"
  }

  # Trim resource requests for a 2× t3.medium system pool.
  set {
    name  = "controller.resources.requests.cpu"
    value = "100m"
  }
  set {
    name  = "controller.resources.requests.memory"
    value = "256Mi"
  }
  set {
    name  = "repoServer.resources.requests.cpu"
    value = "50m"
  }
  set {
    name  = "repoServer.resources.requests.memory"
    value = "128Mi"
  }

  depends_on = [module.eks]
}

resource "helm_release" "external_secrets" {
  name             = "external-secrets"
  repository       = "https://charts.external-secrets.io"
  chart            = "external-secrets"
  version          = "0.10.4"
  namespace        = "external-secrets"
  create_namespace = true

  set {
    name  = "installCRDs"
    value = "true"
  }

  set {
    name  = "serviceAccount.annotations.eks\\.amazonaws\\.com/role-arn"
    value = module.external_secrets_irsa.iam_role_arn
  }

  depends_on = [module.eks, module.external_secrets_irsa]
}

resource "helm_release" "nvidia_device_plugin" {
  name             = "nvidia-device-plugin"
  repository       = "https://nvidia.github.io/k8s-device-plugin"
  chart            = "nvidia-device-plugin"
  version          = "0.16.2"
  namespace        = "kube-system"
  create_namespace = false

  set {
    name  = "tolerations[0].key"
    value = "nvidia.com/gpu"
  }
  set {
    name  = "tolerations[0].operator"
    value = "Exists"
  }
  set {
    name  = "tolerations[0].effect"
    value = "NoSchedule"
  }

  depends_on = [module.eks]
}

# Cluster Autoscaler is a headroom safety-valve for the FIXED system MNG
# (min 2 / max 3): it adds the 3rd node only if platform pods can't fit on 2.
# In practice 2 suffice, so it's usually idle — kept for resilience, not because
# the system pool actively scales. Karpenter (not CA) owns the GPU pool. If you
# never want system-pool autoscaling, removing this release + its IAM is safe.
resource "helm_release" "cluster_autoscaler" {
  name       = "cluster-autoscaler"
  repository = "https://kubernetes.github.io/autoscaler"
  chart      = "cluster-autoscaler"
  version    = "9.43.0"
  namespace  = "kube-system"

  set {
    name  = "autoDiscovery.clusterName"
    value = module.eks.cluster_name
  }
  set {
    name  = "awsRegion"
    value = var.region
  }
  # Pin the SA name explicitly. The chart default is "<release>-<chart>"
  # (i.e., "cluster-autoscaler-aws-cluster-autoscaler"), which doesn't match
  # the IRSA trust policy's expected subject ("kube-system:cluster-autoscaler").
  set {
    name  = "rbac.serviceAccount.name"
    value = "cluster-autoscaler"
  }
  set {
    name  = "rbac.serviceAccount.annotations.eks\\.amazonaws\\.com/role-arn"
    value = module.cluster_autoscaler_irsa.iam_role_arn
  }
  set {
    name  = "extraArgs.scale-down-unneeded-time"
    value = "10m"
  }
  set {
    name  = "extraArgs.scale-down-delay-after-add"
    value = "10m"
  }
  set {
    name  = "extraArgs.balance-similar-node-groups"
    value = "false"
  }
  set {
    name  = "extraArgs.skip-nodes-with-system-pods"
    value = "false"
  }

  depends_on = [module.eks, module.cluster_autoscaler_irsa]
}
