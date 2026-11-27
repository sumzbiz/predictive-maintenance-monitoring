variable "region" {
  type    = string
  default = "ap-south-1"
}

variable "operator_cidr" {
  description = "Your public IP as a /32 (the only source allowed to open Grafana). make plan fills it in."
  type        = string
}

variable "target_names" {
  description = "Logical names of the monitored hosts"
  type        = list(string)
  default     = ["target-1", "target-2"]
  validation {
    condition     = length(var.target_names) <= 2
    error_message = "At most 2 targets: the project is limited to 3 EC2 instances in total."
  }
}

variable "target_instance_type" {
  type    = string
  default = "t3.micro"
}

variable "monitoring_instance_type" {
  type    = string
  default = "t3.small"
}

variable "tags" {
  type = map(string)
  default = {
    Project = "pmims"
    Owner   = "suman"
    Env     = "dev"
  }
}

variable "github_repository" {
  description = "owner/name of the GitHub repository allowed to deploy via OIDC (\"\" = no CD role)"
  type        = string
  default     = ""
}

variable "github_oidc_subject_prefix" {
  description = "OIDC subject prefix of that repository (immutable form with ids; \"\" = repo:<owner>/<name>)"
  type        = string
  default     = ""
}
