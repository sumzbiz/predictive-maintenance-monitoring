# -----------------------------------------------------------------------------
# PMIMS dev environment on AWS (ap-south-1):
#   network     VPC + public subnet + security groups (no SSH, no NAT)
#   artifacts   S3 bucket (models / data / deploy bundles) + ECR repositories
#   targets     2 x t3.micro running the sample app + node-exporter + cAdvisor + Promtail
#   monitoring  1 x t3.small running the monitoring stack (Docker Compose)
# 3 EC2 instances in total (the project limit). Everything is removed by `make destroy`.
# -----------------------------------------------------------------------------
locals {
  name = "pmims"
}

module "network" {
  source        = "../../modules/network"
  name          = local.name
  operator_cidr = var.operator_cidr
}

module "artifacts" {
  source = "../../modules/artifacts"
  name   = local.name
}

# Targets may read the deploy bundle (chaos agent, compose files) - nothing else in S3.
data "aws_iam_policy_document" "target_extra" {
  statement {
    sid       = "ReadDeployBundle"
    actions   = ["s3:GetObject"]
    resources = ["${module.artifacts.bucket_arn}/deploy/*"]
  }
}

module "targets" {
  source   = "../../modules/compute"
  for_each = toset(var.target_names)

  name                = "${local.name}-${each.key}"
  host_name           = each.key
  role                = "target"
  instance_type       = var.target_instance_type
  subnet_id           = module.network.subnet_id
  security_group_id   = module.network.targets_sg_id
  region              = var.region
  root_volume_gb      = 8
  data_disk_mb        = 1024
  swap_mb             = 0
  attach_extra_policy = true
  extra_policy_json   = data.aws_iam_policy_document.target_extra.json
}

module "monitoring" {
  source               = "../../modules/monitoring"
  name                 = "${local.name}-monitoring"
  instance_type        = var.monitoring_instance_type
  subnet_id            = module.network.subnet_id
  security_group_id    = module.network.monitoring_sg_id
  region               = var.region
  artifacts_bucket_arn = module.artifacts.bucket_arn
}

# GitHub Actions CD (Phase 6). Off until github_repository is set (e.g. in terraform.tfvars):
# creating it needs the repository's owner/name.
data "aws_caller_identity" "current" {}

module "github_oidc" {
  source               = "../../modules/github_oidc"
  count                = var.github_repository == "" ? 0 : 1
  repository           = var.github_repository
  subject_prefix       = var.github_oidc_subject_prefix
  region               = var.region
  state_bucket_arn     = "arn:aws:s3:::pmims-tfstate-${data.aws_caller_identity.current.account_id}-${var.region}"
  artifacts_bucket_arn = module.artifacts.bucket_arn
}
