output "state_bucket" {
  description = "S3 bucket holding the Terraform state of envs/dev"
  value       = aws_s3_bucket.state.bucket
}

output "lock_table" {
  description = "DynamoDB table used for state locking"
  value       = aws_dynamodb_table.lock.name
}
