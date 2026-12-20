output "alb_dns_name" {
  description = "Point domain_name here (CNAME or Route 53 alias)"
  value       = aws_lb.main.dns_name
}

output "ecr_repository_url" {
  value = aws_ecr_repository.app.repository_url
}

output "cluster_name" {
  value = aws_ecs_cluster.main.name
}

output "app_secret_arn" {
  description = "Put third-party keys here (docs/deployment.md)"
  value       = aws_secretsmanager_secret.app.arn
}

output "documents_bucket" {
  value = aws_s3_bucket.documents.id
}

output "deploy_role_arn" {
  description = "GitHub repository variable RECRUITOPS_DEPLOY_ROLE_ARN"
  value       = aws_iam_role.deploy.arn
}

output "private_subnet_ids" {
  value = aws_subnet.private[*].id
}

output "task_security_group_id" {
  value = aws_security_group.tasks.id
}

output "oidc_redirect_uri" {
  description = "Register this redirect URI with the identity provider"
  value       = "https://${var.domain_name}/oauth2/idpresponse"
}
