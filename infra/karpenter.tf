# Karpenter — GPU capacity resilience.
#
# Replaces the single-instance-type GPU managed node group with a just-in-time
# provisioner that draws from a multi-instance-type, multi-AZ, spot+on-demand
# pool (see k8s/karpenter/). When one capacity pool is exhausted (the failure we
# hit on 2026-06-10), Karpenter automatically tries the next combination —
# instead of a GPU pod sitting Pending forever.
#
# This submodule creates: the controller IAM role (wired via EKS Pod Identity,
# no IRSA annotations), the node IAM role + instance profile, the SQS
# interruption queue, and the EventBridge rules that feed it spot-interruption
# and instance-health events.
module "karpenter" {
  source  = "terraform-aws-modules/eks/aws//modules/karpenter"
  version = "~> 20.24"

  cluster_name = module.eks.cluster_name

  # Karpenter v1.x IAM permission set.
  enable_v1_permissions = true

  # EKS Pod Identity (modern) instead of IRSA — the module creates the
  # association mapping the karpenter SA to the controller role.
  enable_pod_identity             = true
  create_pod_identity_association = true
  namespace                       = "karpenter"

  # Predictable node role name so the EC2NodeClass can reference it as a constant.
  node_iam_role_use_name_prefix = false
  node_iam_role_name            = "karpenter-${var.cluster_name}"
  node_iam_role_additional_policies = {
    AmazonSSMManagedInstanceCore = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
  }

  tags = var.tags
}

resource "helm_release" "karpenter" {
  name             = "karpenter"
  repository       = "oci://public.ecr.aws/karpenter"
  chart            = "karpenter"
  version          = "1.12.1" # current as of 2026-06-10 (gh aws/karpenter-provider-aws releases)
  namespace        = "karpenter"
  create_namespace = true

  set {
    name  = "settings.clusterName"
    value = module.eks.cluster_name
  }
  set {
    name  = "settings.clusterEndpoint"
    value = module.eks.cluster_endpoint
  }
  set {
    name  = "settings.interruptionQueue"
    value = module.karpenter.queue_name
  }

  # Controller runs on the system pool (the only persistent nodes).
  set {
    name  = "controller.resources.requests.cpu"
    value = "100m"
  }
  set {
    name  = "controller.resources.requests.memory"
    value = "256Mi"
  }
  set {
    name  = "controller.resources.limits.cpu"
    value = "500m"
  }
  set {
    name  = "controller.resources.limits.memory"
    value = "512Mi"
  }

  depends_on = [module.eks, module.karpenter]
}

output "karpenter_node_iam_role_name" {
  description = "Node IAM role name — referenced by the EC2NodeClass in k8s/karpenter/."
  value       = module.karpenter.node_iam_role_name
}

output "karpenter_queue_name" {
  value = module.karpenter.queue_name
}
