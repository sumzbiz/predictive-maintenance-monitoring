# -----------------------------------------------------------------------------
# Artifacts: S3 bucket (model bundles, training data, deploy bundles) + ECR repositories.
# Dev environment: force_destroy / force_delete are on so `make destroy` leaves nothing behind.
# -----------------------------------------------------------------------------
data "aws_caller_identity" "current" {}
data "aws_region" "current" {}

resource "aws_s3_bucket" "artifacts" {
  # checkov:skip=CKV_AWS_18: access logging needs a second bucket; not worth it for dev artifacts
  # checkov:skip=CKV_AWS_144: cross-region replication is out of scope (single-region dev project)
  # checkov:skip=CKV2_AWS_62: no consumer for S3 event notifications
  bucket        = "${var.name}-artifacts-${data.aws_caller_identity.current.account_id}-${data.aws_region.current.region}"
  force_destroy = true
}

resource "aws_s3_bucket_versioning" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "aws:kms" # AWS-managed key aws/s3: free, KMS-audited
    }
    bucket_key_enabled = true
  }
}

resource "aws_s3_bucket_public_access_block" "artifacts" {
  bucket                  = aws_s3_bucket.artifacts.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id
  rule {
    id     = "expire-old-versions"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = 14
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}

resource "aws_ecr_repository" "this" {
  for_each = toset(var.repositories)
  # checkov:skip=CKV_AWS_136: AES256 at rest; a customer-managed KMS key costs $1/month per key
  name                 = "${var.name}/${each.key}"
  image_tag_mutability = "IMMUTABLE" # images are tagged by git SHA; a tag can never be overwritten
  force_delete         = true

  image_scanning_configuration {
    scan_on_push = true # basic vulnerability scan of every pushed image (free)
  }
  encryption_configuration {
    encryption_type = "AES256"
  }
}

resource "aws_ecr_lifecycle_policy" "this" {
  for_each   = aws_ecr_repository.this
  repository = each.value.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep only the 5 most recent images"
      selection = {
        tagStatus   = "any"
        countType   = "imageCountMoreThan"
        countNumber = 5
      }
      action = { type = "expire" }
    }]
  })
}
