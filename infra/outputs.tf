output "cluster_name" {
  value = module.eks.cluster_name
}

output "cluster_endpoint" {
  value = module.eks.cluster_endpoint
}

output "region" {
  value = var.region
}

output "account_id" {
  value = var.account_id
}

output "kubeconfig_cmd" {
  value = "aws --profile ${var.aws_profile} eks update-kubeconfig --region ${var.region} --name ${module.eks.cluster_name}"
}

output "cluster_autoscaler_role_arn" {
  value = module.cluster_autoscaler_irsa.iam_role_arn
}

output "external_secrets_role_arn" {
  value = module.external_secrets_irsa.iam_role_arn
}
