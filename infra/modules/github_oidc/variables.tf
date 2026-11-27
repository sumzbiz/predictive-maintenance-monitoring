variable "repository" {
  description = "GitHub repository as owner/name, e.g. octocat/predictive-maintenance-monitoring"
  type        = string
}

variable "subject_prefix" {
  description = <<-EOT
    Subject prefix of the repository's OIDC tokens. Newer repositories use GitHub's
    immutable subject "repo:<owner>@<owner-id>/<name>@<repo-id>" (read it with
    `gh api repos/<owner>/<name>/actions/oidc/customization/sub`). "" = classic "repo:<owner>/<name>".
  EOT
  type        = string
  default     = ""
}

variable "region" {
  type = string
}

variable "state_bucket_arn" {
  type = string
}

variable "artifacts_bucket_arn" {
  type = string
}
