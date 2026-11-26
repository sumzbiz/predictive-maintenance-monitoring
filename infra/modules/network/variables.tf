variable "name" {
  description = "Name prefix for all network resources"
  type        = string
}

variable "availability_zone" {
  description = "AZ of the public subnet (pinned, so plans never change when AWS adds AZs)"
  type        = string
  default     = "ap-south-1a"
}

variable "vpc_cidr" {
  description = "VPC address range"
  type        = string
  default     = "10.20.0.0/16"
}

variable "operator_cidr" {
  description = "The operator's public IP as a /32 - the only source allowed to reach Grafana"
  type        = string
  validation {
    condition     = can(cidrhost(var.operator_cidr, 0)) && var.operator_cidr != "0.0.0.0/0"
    error_message = "operator_cidr must be a valid CIDR (e.g. 203.0.113.7/32) and not 0.0.0.0/0."
  }
}
