variable "name" {
  description = "Name prefix"
  type        = string
}

variable "repositories" {
  description = "ECR repositories to create (one per service image)"
  type        = list(string)
  default     = ["sample-app", "ml-service", "remediation-service"]
}
