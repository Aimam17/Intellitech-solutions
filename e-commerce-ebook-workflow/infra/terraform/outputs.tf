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
  description = "GitHub repository variable EBOOKFLOW_DEPLOY_ROLE_ARN"
  value       = aws_iam_role.deploy.arn
}

output "private_subnet_ids" {
  value = aws_subnet.private[*].id
}

output "task_security_group_id" {
  value = aws_security_group.tasks.id
}

output "cognito_user_pool_id" {
  description = "Create staff accounts here (admin-only sign-up; MFA required at first sign-in)"
  value       = aws_cognito_user_pool.staff.id
}

output "shopify_webhook_url" {
  description = "Register Shopify webhooks (orders/paid, refunds/create, app/uninstalled and the privacy topics) at this URL"
  value       = "https://${var.domain_name}/webhooks/shopify/<studio-slug>"
}

output "ses_dkim_tokens" {
  description = "Publish these as CNAMEs (<token>._domainkey.<mail_domain> → <token>.dkim.amazonses.com)"
  value       = aws_sesv2_email_identity.sender.dkim_signing_attributes[0].tokens
}
