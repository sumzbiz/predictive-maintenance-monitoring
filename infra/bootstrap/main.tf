# -----------------------------------------------------------------------------
# PMIMS - Terraform remote-state bootstrap (LEFTOVER: kept only so it can be removed).
#
# Created the S3 bucket that stored the state of PMIMS's own AWS environment (envs/dev: the
# two simulated targets + a monitoring server, removed on 2026-12-05; code at git tag
# lab-final) and the DynamoDB table that locked it. The bucket and table still exist (free
# tier); `make destroy-bootstrap` deletes them. CLIENS has its own Terraform (Cliens-main).
# This folder itself keeps a LOCAL state file (chicken-and-egg: the bucket does not exist yet);
# that file is gitignored (*.tfstate*).
# -----------------------------------------------------------------------------
terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = var.tags # every resource gets Project / Owner / Env
  }
}

data "aws_caller_identity" "current" {}

locals {
  # Bucket names are global: the account id makes this one unique.
  state_bucket = "pmims-tfstate-${data.aws_caller_identity.current.account_id}-${var.region}"
}

resource "aws_s3_bucket" "state" {
  # checkov:skip=CKV_AWS_18: access logging needs a second bucket; not worth it for a dev state bucket
  # checkov:skip=CKV_AWS_144: cross-region replication is out of scope (single-region dev project)
  # checkov:skip=CKV2_AWS_62: no consumer for S3 event notifications
  bucket = local.state_bucket
  # Protects the state of the running environment from an accidental `terraform destroy` here.
  # `make destroy-bootstrap` first empties the bucket explicitly.
  force_destroy = false
}

resource "aws_s3_bucket_versioning" "state" {
  bucket = aws_s3_bucket.state.id
  versioning_configuration {
    status = "Enabled" # every state version is kept: a broken apply can be rolled back
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "aws:kms" # AWS-managed key aws/s3: free, KMS-audited
    }
    bucket_key_enabled = true # fewer KMS requests
  }
}

resource "aws_s3_bucket_public_access_block" "state" {
  bucket                  = aws_s3_bucket.state.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    id     = "expire-old-state-versions"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = 30
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}

resource "aws_dynamodb_table" "lock" {
  # checkov:skip=CKV_AWS_119: encrypted with the AWS-owned key; a customer-managed KMS key costs $1/month
  name         = "pmims-tflock"
  billing_mode = "PAY_PER_REQUEST" # no fixed cost; a few requests per apply
  hash_key     = "LockID"

  attribute {
    name = "LockID"
    type = "S"
  }

  point_in_time_recovery {
    enabled = true
  }
  server_side_encryption {
    enabled = true
  }
}
