SHELL := /usr/bin/env bash
.ONESHELL:
.SHELLFLAGS := -eu -o pipefail -c

# === Edit if needed ===
AWS_PROFILE  ?= default
AWS_REGION   ?= us-west-2
# Resolved from the active credentials — never hardcoded.
ACCOUNT_ID   := $(shell aws --profile $(AWS_PROFILE) sts get-caller-identity --query Account --output text 2>/dev/null)
STATE_BUCKET := llmops-tfstate-$(ACCOUNT_ID)-$(AWS_REGION)
LOCK_TABLE   := llmops-tflock

export AWS_PROFILE
export AWS_REGION

.PHONY: help whoami bootstrap init plan apply kubeconfig destroy nuke

help:  ## Show available targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}; {printf "  %-12s %s\n", $$1, $$2}'

whoami:  ## Sanity: confirm AWS account matches expected
	@echo "Profile: $(AWS_PROFILE)  Region: $(AWS_REGION)"
	@echo "Expected account: $(ACCOUNT_ID)"
	@aws --profile $(AWS_PROFILE) sts get-caller-identity

bootstrap:  ## One-time: create S3 bucket + DynamoDB table for tfstate, write backend.hcl
	@echo "Bootstrapping tfstate in $(AWS_REGION) under account $(ACCOUNT_ID)..."
	@aws --profile $(AWS_PROFILE) --region $(AWS_REGION) s3api create-bucket \
		--bucket $(STATE_BUCKET) \
		--create-bucket-configuration LocationConstraint=$(AWS_REGION) 2>/dev/null \
		|| echo "  bucket already exists (ok)"
	@aws --profile $(AWS_PROFILE) --region $(AWS_REGION) s3api put-bucket-versioning \
		--bucket $(STATE_BUCKET) --versioning-configuration Status=Enabled
	@aws --profile $(AWS_PROFILE) --region $(AWS_REGION) s3api put-bucket-encryption \
		--bucket $(STATE_BUCKET) --server-side-encryption-configuration \
		'{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
	@aws --profile $(AWS_PROFILE) --region $(AWS_REGION) s3api put-public-access-block \
		--bucket $(STATE_BUCKET) --public-access-block-configuration \
		BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
	@aws --profile $(AWS_PROFILE) --region $(AWS_REGION) dynamodb create-table \
		--table-name $(LOCK_TABLE) \
		--attribute-definitions AttributeName=LockID,AttributeType=S \
		--key-schema AttributeName=LockID,KeyType=HASH \
		--billing-mode PAY_PER_REQUEST 2>/dev/null \
		|| echo "  lock table already exists (ok)"
	@printf 'bucket         = "%s"\nkey            = "phase1/eks.tfstate"\nregion         = "%s"\ndynamodb_table = "%s"\nencrypt        = true\n' \
		"$(STATE_BUCKET)" "$(AWS_REGION)" "$(LOCK_TABLE)" > backend.hcl
	@echo "Wrote backend.hcl. Next: make init"

init:  ## Initialize Terraform with the S3 backend
	terraform init -backend-config=backend.hcl

plan:  ## Show what Terraform would change
	terraform plan -out=tf.plan

apply: plan  ## Plan, then apply — never applies a stale saved tf.plan
	terraform apply tf.plan

kubeconfig:  ## Write kubeconfig for this cluster
	$$(terraform output -raw kubeconfig_cmd)

destroy:  ## Destroy all infrastructure
	terraform destroy -auto-approve

nuke:  ## GPU-safe teardown: reclaim Karpenter nodes first, destroy, then sweep orphans
	# Scale the GPU workload to zero, then let Karpenter terminate the GPU node
	# BEFORE Terraform removes the Karpenter controller. If the controller goes
	# first, the node is orphaned — a live g6 keeps billing at ~$1/hr until swept.
	-kubectl scale deployment -n llm vllm --replicas=0
	-kubectl delete nodeclaims --all --wait=true --timeout=180s
	$(MAKE) destroy
	# Belt-and-suspenders sweep: any GPU instance Karpenter didn't reclaim, plus
	# the EBS volumes the CSI driver leaves behind if PVCs outlive it.
	@echo "Sweeping orphaned GPU instances + available EBS volumes..."
	-aws --profile $(AWS_PROFILE) --region $(AWS_REGION) ec2 describe-instances \
		--filters "Name=instance-type,Values=g5.*,g6.*" "Name=instance-state-name,Values=running,pending" \
		--query 'Reservations[].Instances[].InstanceId' --output text \
		| tr '\t' '\n' | grep . | xargs -r -I{} aws --profile $(AWS_PROFILE) --region $(AWS_REGION) ec2 terminate-instances --instance-ids {}
	-aws --profile $(AWS_PROFILE) --region $(AWS_REGION) ec2 describe-volumes \
		--filters Name=status,Values=available --query 'Volumes[].VolumeId' --output text \
		| tr '\t' '\n' | grep . | xargs -r -I{} aws --profile $(AWS_PROFILE) --region $(AWS_REGION) ec2 delete-volume --volume-id {}
	@echo "Teardown + sweep complete."
