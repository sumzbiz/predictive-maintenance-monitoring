# -----------------------------------------------------------------------------
# GitHub Actions -> AWS without stored keys (OIDC). GitHub issues a short-lived token per
# workflow run; AWS trusts it only for THIS repository's main branch / `dev` environment and
# lets it assume a role that can do exactly what the CD workflow needs.
# -----------------------------------------------------------------------------
data "aws_caller_identity" "current" {}

# Immutable subjects contain the numeric owner/repo ids, so a deleted and re-created repository
# with the same name can NOT deploy - no wildcard is used for the ids on purpose.
locals {
  subject = var.subject_prefix != "" ? var.subject_prefix : "repo:${var.repository}"
}

resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

data "aws_iam_policy_document" "trust" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.github.arn]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }
    condition {
      test     = "StringLike"
      variable = "token.actions.githubusercontent.com:sub"
      values = [
        "${local.subject}:ref:refs/heads/main",
        "${local.subject}:environment:dev",
      ]
    }
  }
}

resource "aws_iam_role" "github" {
  name                 = "pmims-github-actions"
  assume_role_policy   = data.aws_iam_policy_document.trust.json
  max_session_duration = 3600
}

data "aws_iam_policy_document" "permissions" {
  statement {
    sid       = "EcrLogin"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }
  statement {
    sid = "EcrPushPmims"
    actions = [
      "ecr:BatchCheckLayerAvailability", "ecr:InitiateLayerUpload", "ecr:UploadLayerPart",
      "ecr:CompleteLayerUpload", "ecr:PutImage", "ecr:BatchGetImage", "ecr:DescribeImages",
      "ecr:GetDownloadUrlForLayer",
    ]
    resources = ["arn:aws:ecr:${var.region}:${data.aws_caller_identity.current.account_id}:repository/pmims/*"]
  }
  statement {
    sid       = "ReadTerraformState"
    actions   = ["s3:ListBucket", "s3:GetObject"]
    resources = [var.state_bucket_arn, "${var.state_bucket_arn}/*"]
  }
  statement {
    sid       = "DeployBundle"
    actions   = ["s3:ListBucket", "s3:GetObject", "s3:PutObject"]
    resources = [var.artifacts_bucket_arn, "${var.artifacts_bucket_arn}/*"]
  }
  statement {
    sid       = "RunOnlyTheShellDocument"
    actions   = ["ssm:SendCommand"]
    resources = ["arn:aws:ssm:${var.region}::document/AWS-RunShellScript"]
  }
  statement {
    sid       = "RunOnlyOnPmimsInstances"
    actions   = ["ssm:SendCommand"]
    resources = ["arn:aws:ec2:${var.region}:${data.aws_caller_identity.current.account_id}:instance/*"]
    condition {
      test     = "StringEquals"
      variable = "ssm:resourceTag/Project"
      values   = ["pmims"]
    }
  }
  statement {
    sid       = "CommandResultsAndDiscovery"
    actions   = ["ssm:GetCommandInvocation", "ssm:ListCommandInvocations", "ec2:DescribeInstances"]
    resources = ["*"]
  }
  statement {
    sid       = "PmimsParameters"
    actions   = ["ssm:GetParameter", "ssm:PutParameter", "ssm:AddTagsToResource"]
    resources = ["arn:aws:ssm:${var.region}:${data.aws_caller_identity.current.account_id}:parameter/pmims/*"]
  }
}

resource "aws_iam_role_policy" "github" {
  name   = "pmims-github-actions-cd"
  role   = aws_iam_role.github.id
  policy = data.aws_iam_policy_document.permissions.json
}
