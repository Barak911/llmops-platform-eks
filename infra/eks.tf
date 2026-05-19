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

  cluster_addons = {
    coredns                = { most_recent = true }
    kube-proxy             = { most_recent = true }
    vpc-cni                = { most_recent = true }
    eks-pod-identity-agent = { most_recent = true }

    # EBS CSI driver — required for dynamic PVC provisioning. EKS >=1.23
    # dropped the in-tree gp2 provisioner; without this addon any PVC
    # would hang in Pending.
    aws-ebs-csi-driver = {
      most_recent              = true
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
