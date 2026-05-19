variable "account_id" {
  description = "AWS account ID. Used as a hard guard so Terraform refuses to apply against any other account."
  type        = string
}

variable "aws_profile" {
  description = "Named AWS profile to use for all calls. Pin this to your personal profile to avoid cross-account accidents."
  type        = string
  default     = "default"
}

variable "region" {
  type    = string
  default = "us-west-2"
}

variable "cluster_name" {
  type    = string
  default = "llmops-sandbox"
}

variable "cluster_version" {
  description = "EKS Kubernetes version. Pick from STANDARD_SUPPORT only — query with `aws eks describe-cluster-versions`. As of 2026-05-19, 1.35 is the default standard-support version; 1.30-1.32 are in extended support (~6× control plane cost)."
  type        = string
  default     = "1.35"
}


variable "budget_alert_email" {
  description = "Email address that receives AWS Budgets threshold alerts."
  type        = string
}

variable "monthly_budget_usd" {
  description = "Monthly cost threshold (USD). Alerts fire at 50%, 80%, and 100%-forecast."
  type        = number
  default     = 30
}

variable "cluster_endpoint_public_access_cidrs" {
  description = "REQUIRED. CIDRs allowed to reach the public EKS API endpoint. No default — you must set this explicitly in terraform.tfvars (use your IP as /32). Do not use 0.0.0.0/0 outside a throwaway sandbox."
  type        = list(string)
  # No default: fail closed. An open control-plane endpoint should be a conscious,
  # explicit choice, never the value you get by forgetting to set this.
  validation {
    condition     = length(var.cluster_endpoint_public_access_cidrs) > 0
    error_message = "Set cluster_endpoint_public_access_cidrs in terraform.tfvars (your IP/32). Refusing to default the public EKS API endpoint open."
  }
}

variable "tags" {
  type = map(string)
  default = {
    Project     = "llmops-platform"
    Environment = "sandbox"
    ManagedBy   = "terraform"
    Owner       = "barak911"
  }
}
