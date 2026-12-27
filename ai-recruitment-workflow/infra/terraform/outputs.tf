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

output "cloudfront_domain_name" {
  description = "With CloudFront: point domain_name (CNAME/alias) here, and origin_domain_name at the ALB"
  value       = var.enable_cloudfront ? aws_cloudfront_distribution.main[0].domain_name : null
}

output "cognito_user_pool_id" {
  description = "With Cognito sign-in: create staff users here (MFA is required)"
  value       = var.auth_provider == "cognito" ? aws_cognito_user_pool.staff[0].id : null
}

output "prometheus_workspace_endpoint" {
  value = var.enable_managed_prometheus ? aws_prometheus_workspace.main[0].prometheus_endpoint : null
}

output "integrations_secret_arn" {
  description = "Teams webhook, Voyage key, OpenTelemetry headers, Lever/Bullhorn credentials"
  value       = aws_secretsmanager_secret.integrations.arn
}
