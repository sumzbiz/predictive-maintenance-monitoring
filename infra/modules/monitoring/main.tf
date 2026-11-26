# -----------------------------------------------------------------------------
# Monitoring server = a compute host + the extra rights the monitoring stack needs.
# Every extra permission is scoped as tightly as the AWS API allows:
#   * S3                read/write ONLY the PMIMS artifacts bucket (models, data, deploy bundle)
#   * EC2 Describe      Prometheus discovers the targets by tag (read-only API)
#   * SSM SendCommand   remediation: ONLY the AWS-RunShellScript document, and ONLY on
#                       instances tagged Project=pmims AND Role=target
#   * SSM parameters    read /pmims/* (the Slack webhook, a SecureString)
# -----------------------------------------------------------------------------
data "aws_caller_identity" "current" {}

data "aws_iam_policy_document" "monitoring" {
  statement {
    sid       = "ArtifactsBucketList"
    actions   = ["s3:ListBucket"]
    resources = [var.artifacts_bucket_arn]
  }
  statement {
    sid       = "ArtifactsBucketObjects"
    actions   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
    resources = ["${var.artifacts_bucket_arn}/*"]
  }
  statement {
    sid       = "DiscoverTargets"
    actions   = ["ec2:DescribeInstances", "ec2:DescribeAvailabilityZones"]
    resources = ["*"] # Describe* APIs do not support resource-level permissions
  }
  statement {
    sid       = "RunOnlyTheShellDocument"
    actions   = ["ssm:SendCommand"]
    resources = ["arn:aws:ssm:${var.region}::document/AWS-RunShellScript"]
  }
  statement {
    sid       = "RunOnlyOnPmimsTargets"
    actions   = ["ssm:SendCommand"]
    resources = ["arn:aws:ec2:${var.region}:${data.aws_caller_identity.current.account_id}:instance/*"]
    condition {
      test     = "StringEquals"
      variable = "ssm:resourceTag/Project"
      values   = ["pmims"]
    }
    condition {
      test     = "StringEquals"
      variable = "ssm:resourceTag/Role"
      values   = ["target"]
    }
  }
  statement {
    sid       = "ReadCommandResults"
    actions   = ["ssm:GetCommandInvocation", "ssm:ListCommandInvocations", "ssm:ListCommands"]
    resources = ["*"]
  }
  statement {
    sid       = "ReadPmimsParameters"
    actions   = ["ssm:GetParameter", "ssm:GetParameters"]
    resources = ["arn:aws:ssm:${var.region}:${data.aws_caller_identity.current.account_id}:parameter/pmims/*"]
  }
}

module "host" {
  source = "../compute"

  name                = var.name
  host_name           = "monitoring"
  role                = "monitoring"
  instance_type       = var.instance_type
  subnet_id           = var.subnet_id
  security_group_id   = var.security_group_id
  region              = var.region
  root_volume_gb      = var.root_volume_gb
  swap_mb             = var.swap_mb
  imds_hop_limit      = 2 # containers (ml-service, remediation, Prometheus EC2 SD) use the role
  attach_extra_policy = true
  extra_policy_json   = data.aws_iam_policy_document.monitoring.json
}
