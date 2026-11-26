variable "name" {
  description = "Resource name, e.g. pmims-target-1"
  type        = string
}

variable "host_name" {
  description = "Logical host name used in metrics, e.g. target-1 or monitoring"
  type        = string
}

variable "role" {
  description = "target or monitoring (selects the user_data steps)"
  type        = string
  validation {
    condition     = contains(["target", "monitoring"], var.role)
    error_message = "role must be target or monitoring."
  }
}

variable "instance_type" {
  type = string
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

variable "root_volume_gb" {
  type    = number
  default = 8
}

variable "swap_mb" {
  description = "Swap file size (0 = none)"
  type        = number
  default     = 0
}

variable "data_disk_mb" {
  description = "Size of the /data filesystem used by the app and the disk-fill experiment (0 = none)"
  type        = number
  default     = 0
}

variable "imds_hop_limit" {
  type    = number
  default = 1
}

variable "attach_extra_policy" {
  description = "Attach extra_policy_json (a bool, because the JSON itself is only known at apply)"
  type        = bool
  default     = false
}

variable "extra_policy_json" {
  description = "Optional additional IAM policy (JSON) for the instance role"
  type        = string
  default     = null
}
