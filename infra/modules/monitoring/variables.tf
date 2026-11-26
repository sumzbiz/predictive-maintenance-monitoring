variable "name" {
  type    = string
  default = "pmims-monitoring"
}

variable "instance_type" {
  description = "t3.small (2 GB) + 2 GB swap: see the sizing note in docs/PLAN.md"
  type        = string
  default     = "t3.small"
}

variable "subnet_id" {
  type = string
}

variable "security_group_id" {
  type = string
}

variable "region" {
  type = string
}

variable "artifacts_bucket_arn" {
  type = string
}

variable "root_volume_gb" {
  type    = number
  default = 30
}

variable "swap_mb" {
  type    = number
  default = 2048
}
