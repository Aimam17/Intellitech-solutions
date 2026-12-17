output "instance_id" {
  description = "Connect with: aws ssm start-session --target <id> --document-name AWS-StartPortForwardingSession --parameters portNumber=8000,localPortNumber=8000"
  value       = aws_instance.app.id
}

output "documents_bucket" {
  value = aws_s3_bucket.documents.bucket
}

output "kms_key_arn" {
  value = aws_kms_key.main.arn
}

output "app_env_secret_arn" {
  value = aws_secretsmanager_secret.app_env.arn
}
