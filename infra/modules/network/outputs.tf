output "vpc_id" {
  value = aws_vpc.this.id
}

output "subnet_id" {
  value = aws_subnet.public.id
}

output "monitoring_sg_id" {
  value = aws_security_group.monitoring.id
}

output "targets_sg_id" {
  value = aws_security_group.targets.id
}
