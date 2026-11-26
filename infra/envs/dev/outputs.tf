output "grafana_url" {
  description = "Grafana (reachable only from operator_cidr)"
  value       = "http://${module.monitoring.public_ip}:3000"
}

output "monitoring_instance_id" {
  value = module.monitoring.instance_id
}

output "monitoring_private_ip" {
  value = module.monitoring.private_ip
}

output "target_instance_ids" {
  description = "target name -> EC2 instance id"
  value       = { for k, m in module.targets : k => m.instance_id }
}

output "target_private_ips" {
  value = { for k, m in module.targets : k => m.private_ip }
}

output "artifacts_bucket" {
  value = module.artifacts.bucket_name
}

output "ecr_repositories" {
  value = module.artifacts.repository_urls
}

output "github_actions_role_arn" {
  description = "GitHub repository variable AWS_DEPLOY_ROLE_ARN (empty until github_repository is set)"
  value       = try(module.github_oidc[0].role_arn, "")
}
