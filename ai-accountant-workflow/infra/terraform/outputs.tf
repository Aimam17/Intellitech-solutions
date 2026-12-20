output "instance_id" {
  description = "Dashboard: aws ssm start-session --target <id> --document-name AWS-StartPortForwardingSession --parameters portNumber=4180,localPortNumber=4180"
  value       = aws_instance.app.id
}

output "documents_bucket" {
  value = aws_s3_bucket.documents.bucket
}

output "ops_bucket" {
  description = "Release bundles (releases/) and database backups (db-backups/)"
  value       = aws_s3_bucket.ops.bucket
}

output "ecr_repository_url" {
  value = aws_ecr_repository.app.repository_url
}

output "kms_key_arn" {
  value = aws_kms_key.main.arn
}

output "app_env_secret_arn" {
  value = aws_secretsmanager_secret.app_env.arn
}

output "log_group" {
  value = aws_cloudwatch_log_group.app.name
}

output "deploy_role_arn" {
  description = "Set as the AWS_DEPLOY_ROLE_ARN variable of the GitHub 'production' environment"
  value       = try(aws_iam_role.deploy[0].arn, "")
}

output "alerts_topic_arn" {
  value = aws_sns_topic.alerts.arn
}
