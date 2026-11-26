variable "repository" {
  description = "GitHub repository as owner/name, e.g. octocat/predictive-maintenance-monitoring"
  type        = string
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
