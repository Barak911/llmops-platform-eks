module "eks" {
  source  = "terraform-aws-modules/eks/aws"
  version = "~> 20.24"

  cluster_name    = var.cluster_name
  cluster_version = var.cluster_version

  vpc_id     = module.vpc.vpc_id
  subnet_ids = module.vpc.private_subnets

  cluster_endpoint_private_access      = true
  cluster_endpoint_public_access       = true
  cluster_endpoint_public_access_cidrs = var.cluster_endpoint_public_access_cidrs

  enable_cluster_creator_admin_permissions = true
  enable_irsa                              = true

  # Karpenter discovers the node security group by this tag.
  node_security_group_tags = {
    "karpenter.sh/discovery" = var.cluster_name
  }

  # Addons pinned to the EKS 1.35 default versions (verified via
  # `aws eks describe-addon-versions --kubernetes-version 1.35` on 2026-06-13),
  # not `most_recent = true`. Same pinning discipline as the charts and images:
  # an addon version is a deliberate, reviewable bump on cluster upgrade, not a
  # silent change that drifts the cluster on the next apply.
  cluster_addons = {
    coredns    = { addon_version = "v1.13.2-eksbuild.4" }
    kube-proxy = { addon_version = "v1.35.3-eksbuild.2" }
    vpc-cni = {
      addon_version = "v1.21.1-eksbuild.1"
      # Turn on the VPC CNI's NetworkPolicy controller — without this, k8s
      # NetworkPolicies are silently no-ops on EKS. Enforces k8s/networkpolicy/.
      configuration_values = jsonencode({ enableNetworkPolicy = "true" })
    }
    eks-pod-identity-agent = { addon_version = "v1.3.10-eksbuild.3" }

    # EBS CSI driver — required for dynamic PVC provisioning. EKS >=1.23
    # dropped the in-tree gp2 provisioner; without this addon any PVC
    # would hang in Pending.
    aws-ebs-csi-driver = {
      addon_version            = "v1.61.1-eksbuild.1"
      service_account_role_arn = module.ebs_csi_irsa.iam_role_arn
    }
  }

  eks_managed_node_groups = {
    # System pool only. Hosts the platform's control components (Argo CD, ESO,
    # Prometheus, LiteLLM, the Karpenter controller itself). GPU nodes are NOT
    # a managed node group anymore — Karpenter provisions them on demand from a
    # multi-instance-type / multi-AZ / spot+on-demand pool, which is far more
    # resilient to capacity exhaustion than a single-instance-type ASG. See
    # karpenter.tf + k8s/karpenter/.
    system = {
      instance_types = ["t3.medium"]
      min_size       = 2
      max_size       = 3
      desired_size   = 2

      labels = { role = "system" }
    }
  }
}
