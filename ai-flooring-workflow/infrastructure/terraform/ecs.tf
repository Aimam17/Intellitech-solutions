# ---------------------------------------------------------------- load balancer
resource "aws_security_group" "alb" {
  name        = "${local.name}-alb"
  description = "HTTPS from the internet to the load balancer"
  vpc_id      = aws_vpc.main.id
}

# Without CloudFront the ALB is the public entry point; with it, only CloudFront's origin-facing addresses reach
# the ALB (and a WAF rule checks the secret origin header, so other CloudFront distributions cannot use it).
resource "aws_vpc_security_group_ingress_rule" "alb_https" {
  count             = var.enable_cloudfront ? 0 : 1
  description       = "HTTPS from the internet"
  security_group_id = aws_security_group.alb.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
}

resource "aws_vpc_security_group_ingress_rule" "alb_http" {
  #checkov:skip=CKV_AWS_260:Port 80 only answers with a redirect to HTTPS (listener http)
  count             = var.enable_cloudfront ? 0 : 1
  description       = "HTTP, redirected to HTTPS"
  security_group_id = aws_security_group.alb.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = 80
  to_port           = 80
}

data "aws_ec2_managed_prefix_list" "cloudfront" {
  count = var.enable_cloudfront ? 1 : 0
  name  = "com.amazonaws.global.cloudfront.origin-facing"
}

resource "aws_vpc_security_group_ingress_rule" "alb_from_cloudfront" {
  count             = var.enable_cloudfront ? 1 : 0
  description       = "HTTPS from CloudFront origin-facing addresses"
  security_group_id = aws_security_group.alb.id
  prefix_list_id    = data.aws_ec2_managed_prefix_list.cloudfront[0].id
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
}

moved {
  from = aws_vpc_security_group_ingress_rule.alb_https
  to   = aws_vpc_security_group_ingress_rule.alb_https[0]
}

moved {
  from = aws_vpc_security_group_ingress_rule.alb_http
  to   = aws_vpc_security_group_ingress_rule.alb_http[0]
}

resource "aws_vpc_security_group_egress_rule" "alb_to_tasks" {
  description                  = "To application tasks"
  security_group_id            = aws_security_group.alb.id
  referenced_security_group_id = aws_security_group.tasks.id
  ip_protocol                  = "tcp"
  from_port                    = 8000
  to_port                      = 8000
}

# The ALB's OIDC action calls the identity provider's token and user-info endpoints.
resource "aws_vpc_security_group_egress_rule" "alb_to_idp" {
  description       = "HTTPS to the identity provider (sign-in)"
  security_group_id = aws_security_group.alb.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
}

resource "aws_s3_bucket" "alb_logs" {
  #checkov:skip=CKV_AWS_18:This bucket is the access-log destination itself
  #checkov:skip=CKV_AWS_21:Write-once log objects that expire after 400 days
  #checkov:skip=CKV_AWS_144:Logs stay in the region they describe
  #checkov:skip=CKV_AWS_145:ALB access logs support SSE-S3 only
  #checkov:skip=CKV2_AWS_62:No consumers of new-object events for logs
  bucket        = "${local.name}-alb-logs-${local.account_id}"
  force_destroy = false
}

resource "aws_s3_bucket_public_access_block" "alb_logs" {
  bucket                  = aws_s3_bucket.alb_logs.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "alb_logs" {
  bucket = aws_s3_bucket.alb_logs.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256" # ALB access logs support SSE-S3 only
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "alb_logs" {
  bucket = aws_s3_bucket.alb_logs.id
  rule {
    id     = "expire"
    status = "Enabled"
    filter {}
    expiration {
      days = 400
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
}

data "aws_elb_service_account" "main" {}

resource "aws_s3_bucket_policy" "alb_logs" {
  bucket = aws_s3_bucket.alb_logs.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "ElbWrite"
        Effect    = "Allow"
        Principal = { AWS = data.aws_elb_service_account.main.arn }
        Action    = "s3:PutObject"
        Resource  = "${aws_s3_bucket.alb_logs.arn}/alb/AWSLogs/${local.account_id}/*"
      },
      {
        Sid       = "LogDeliveryWrite"
        Effect    = "Allow"
        Principal = { Service = "logdelivery.elasticloadbalancing.amazonaws.com" }
        Action    = "s3:PutObject"
        Resource  = "${aws_s3_bucket.alb_logs.arn}/alb/AWSLogs/${local.account_id}/*"
      },
      {
        Sid       = "TLSOnly"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [aws_s3_bucket.alb_logs.arn, "${aws_s3_bucket.alb_logs.arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
    ]
  })
}

resource "aws_lb" "main" {
  #checkov:skip=CKV2_AWS_76:The attached web ACL runs AWSManagedRulesKnownBadInputsRuleSet (Log4j rules included)
  name                       = local.name
  load_balancer_type         = "application"
  internal                   = false
  security_groups            = [aws_security_group.alb.id]
  subnets                    = aws_subnet.public[*].id
  drop_invalid_header_fields = true
  enable_deletion_protection = true
  idle_timeout               = 120
  access_logs {
    bucket  = aws_s3_bucket.alb_logs.id
    prefix  = "alb"
    enabled = true
  }
  depends_on = [aws_s3_bucket_policy.alb_logs]
}

resource "aws_lb_target_group" "api" {
  name                 = local.name
  port                 = 8000
  protocol             = "HTTP"
  target_type          = "ip"
  vpc_id               = aws_vpc.main.id
  deregistration_delay = 30
  health_check {
    path                = "/ready"
    matcher             = "200"
    interval            = 15
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }
}

resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.main.arn
  port              = 80
  protocol          = "HTTP"
  default_action {
    type = "redirect"
    redirect {
      port        = "443"
      protocol    = "HTTPS"
      status_code = "HTTP_301"
    }
  }
}

# Staff routes: the ALB signs flooring company staff in (the company's identity provider, or Cognito) and passes a signed
# x-amzn-oidc-data header, which the API verifies against this load balancer's ARN and AWS's public key.
resource "aws_lb_listener" "https" {
  load_balancer_arn = aws_lb.main.arn
  port              = 443
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = var.certificate_arn

  dynamic "default_action" {
    for_each = var.auth_provider == "oidc" ? [1] : []
    content {
      type  = "authenticate-oidc"
      order = 1
      authenticate_oidc {
        issuer                     = var.oidc_issuer
        authorization_endpoint     = var.oidc_authorization_endpoint
        token_endpoint             = var.oidc_token_endpoint
        user_info_endpoint         = var.oidc_user_info_endpoint
        client_id                  = var.oidc_client_id
        client_secret              = var.oidc_client_secret
        scope                      = "openid email profile"
        session_timeout            = 28800
        on_unauthenticated_request = "authenticate"
      }
    }
  }
  dynamic "default_action" {
    for_each = var.auth_provider == "cognito" ? [1] : []
    content {
      type  = "authenticate-cognito"
      order = 1
      authenticate_cognito {
        user_pool_arn              = aws_cognito_user_pool.staff[0].arn
        user_pool_client_id        = aws_cognito_user_pool_client.alb[0].id
        user_pool_domain           = aws_cognito_user_pool_domain.staff[0].domain
        scope                      = "openid email"
        session_timeout            = 28800
        on_unauthenticated_request = "authenticate"
      }
    }
  }
  default_action {
    type             = "forward"
    order            = 2
    target_group_arn = aws_lb_target_group.api.arn
  }

  lifecycle {
    precondition {
      condition     = var.auth_provider == "cognito" || (var.oidc_issuer != "" && var.oidc_client_id != "" && var.oidc_client_secret != "")
      error_message = "auth_provider = \"oidc\" needs the oidc_* variables (or use auth_provider = \"cognito\")."
    }
  }
}

# The homeowner portal, customer proposal links, the white-label visualizer, the Stripe webhook and health checks
# have their own credentials (emailed links, widget keys with frame-ancestors checks, signatures) and must work for
# people outside the company's identity provider. An ALB condition takes at most five patterns, hence two rules.
resource "aws_lb_listener_rule" "public" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 10
  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.api.arn
  }
  condition {
    path_pattern {
      values = ["/home", "/homeowner/*", "/p", "/proposal-link*", "/health"]
    }
  }
}

resource "aws_lb_listener_rule" "public_widget" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 11
  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.api.arn
  }
  condition {
    path_pattern {
      values = ["/v/*", "/widget/*", "/static/*", "/billing/webhook"]
    }
  }
}

# Management API (agent controls, dead letters, incidents): its own service and target group. The ALB signs the
# operator in first; the application then requires a platform administrator AND the X-Management-Token header.
# management_cidrs narrows it further to the operator's network.
resource "aws_lb_target_group" "management" {
  #checkov:skip=CKV_AWS_378:TLS ends at the load balancer; the hop to the task stays inside private subnets (same as the api target group)
  name                 = "${local.name}-mgmt"
  port                 = 8000
  protocol             = "HTTP"
  target_type          = "ip"
  vpc_id               = aws_vpc.main.id
  deregistration_delay = 20
  health_check {
    path                = "/health"
    matcher             = "200"
    interval            = 15
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }
}

resource "aws_lb_listener_rule" "management" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 8
  dynamic "action" {
    for_each = var.auth_provider == "oidc" ? [1] : []
    content {
      type  = "authenticate-oidc"
      order = 1
      authenticate_oidc {
        issuer                     = var.oidc_issuer
        authorization_endpoint     = var.oidc_authorization_endpoint
        token_endpoint             = var.oidc_token_endpoint
        user_info_endpoint         = var.oidc_user_info_endpoint
        client_id                  = var.oidc_client_id
        client_secret              = var.oidc_client_secret
        scope                      = "openid email profile"
        session_timeout            = 3600
        on_unauthenticated_request = "authenticate"
      }
    }
  }
  dynamic "action" {
    for_each = var.auth_provider == "cognito" ? [1] : []
    content {
      type  = "authenticate-cognito"
      order = 1
      authenticate_cognito {
        user_pool_arn              = aws_cognito_user_pool.staff[0].arn
        user_pool_client_id        = aws_cognito_user_pool_client.alb[0].id
        user_pool_domain           = aws_cognito_user_pool_domain.staff[0].domain
        scope                      = "openid email"
        session_timeout            = 3600
        on_unauthenticated_request = "authenticate"
      }
    }
  }
  action {
    type             = "forward"
    order            = 2
    target_group_arn = aws_lb_target_group.management.arn
  }
  condition {
    path_pattern {
      values = ["/manage", "/manage/*"]
    }
  }
  condition {
    source_ip {
      values = var.management_cidrs
    }
  }
}

# Prometheus metrics are scraped inside the task (ADOT sidecar on localhost); never served publicly.
resource "aws_lb_listener_rule" "metrics_closed" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 5
  action {
    type = "fixed-response"
    fixed_response {
      content_type = "text/plain"
      message_body = "not found"
      status_code  = "404"
    }
  }
  condition {
    path_pattern {
      values = ["/metrics", "/metrics/*"]
    }
  }
}

# ---------------------------------------------------------------- web application firewall
resource "aws_wafv2_web_acl" "main" {
  name  = local.name
  scope = "REGIONAL"
  default_action {
    allow {}
  }

  # With CloudFront in front: only requests that carry the distribution's secret origin header get through.
  dynamic "rule" {
    for_each = var.enable_cloudfront ? [1] : []
    content {
      name     = "origin-verify"
      priority = 1
      action {
        block {}
      }
      statement {
        not_statement {
          statement {
            byte_match_statement {
              search_string         = random_password.origin_verify[0].result
              positional_constraint = "EXACTLY"
              field_to_match {
                single_header {
                  name = "x-origin-verify"
                }
              }
              text_transformation {
                priority = 0
                type     = "NONE"
              }
            }
          }
        }
      }
      visibility_config {
        cloudwatch_metrics_enabled = true
        metric_name                = "origin-verify"
        sampled_requests_enabled   = false
      }
    }
  }

  rule {
    name     = "aws-common"
    priority = 10
    override_action {
      none {}
    }
    statement {
      managed_rule_group_statement {
        vendor_name = "AWS"
        name        = "AWSManagedRulesCommonRuleSet"
        # Résumé uploads are larger than the rule's 8 KB body limit; the API enforces its own size cap.
        rule_action_override {
          name = "SizeRestrictions_BODY"
          action_to_use {
            count {}
          }
        }
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "aws-common"
      sampled_requests_enabled   = true
    }
  }

  rule {
    name     = "aws-known-bad-inputs"
    priority = 20
    override_action {
      none {}
    }
    statement {
      managed_rule_group_statement {
        vendor_name = "AWS"
        name        = "AWSManagedRulesKnownBadInputsRuleSet"
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "aws-known-bad-inputs"
      sampled_requests_enabled   = true
    }
  }

  rule {
    name     = "aws-ip-reputation"
    priority = 30
    override_action {
      none {}
    }
    statement {
      managed_rule_group_statement {
        vendor_name = "AWS"
        name        = "AWSManagedRulesAmazonIpReputationList"
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "aws-ip-reputation"
      sampled_requests_enabled   = true
    }
  }

  # Applications and portal links are the unauthenticated surface: limit them tightly per address.
  rule {
    name     = "rate-public"
    priority = 40
    action {
      block {}
    }
    statement {
      rate_based_statement {
        limit              = var.waf_public_rate_limit
        aggregate_key_type = "IP"
        # White-label renders (CPU) and homeowner sign-in emails: the public paths worth limiting tightly.
        scope_down_statement {
          or_statement {
            statement {
              byte_match_statement {
                search_string         = "/widget/"
                positional_constraint = "STARTS_WITH"
                field_to_match {
                  uri_path {}
                }
                text_transformation {
                  priority = 0
                  type     = "LOWERCASE"
                }
              }
            }
            statement {
              byte_match_statement {
                search_string         = "/homeowner/signin"
                positional_constraint = "STARTS_WITH"
                field_to_match {
                  uri_path {}
                }
                text_transformation {
                  priority = 0
                  type     = "LOWERCASE"
                }
              }
            }
          }
        }
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "rate-public"
      sampled_requests_enabled   = true
    }
  }

  rule {
    name     = "rate-all"
    priority = 50
    action {
      block {}
    }
    statement {
      rate_based_statement {
        limit              = var.waf_rate_limit
        aggregate_key_type = "IP"
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "rate-all"
      sampled_requests_enabled   = true
    }
  }

  visibility_config {
    cloudwatch_metrics_enabled = true
    metric_name                = local.name
    sampled_requests_enabled   = true
  }
}

resource "aws_wafv2_web_acl_association" "main" {
  resource_arn = aws_lb.main.arn
  web_acl_arn  = aws_wafv2_web_acl.main.arn
}

resource "aws_cloudwatch_log_group" "waf" {
  name              = "aws-waf-logs-${local.name}"
  retention_in_days = 400
  kms_key_id        = aws_kms_key.main.arn
}

resource "aws_wafv2_web_acl_logging_configuration" "main" {
  resource_arn            = aws_wafv2_web_acl.main.arn
  log_destination_configs = [aws_cloudwatch_log_group.waf.arn]
  redacted_fields {
    single_header {
      name = "x-portal-token"
    }
  }
  redacted_fields {
    single_header {
      name = "cookie"
    }
  }
}

# ---------------------------------------------------------------- ECS
resource "aws_security_group" "tasks" {
  name        = "${local.name}-tasks"
  description = "Application tasks: from the load balancer only"
  vpc_id      = aws_vpc.main.id
}

resource "aws_vpc_security_group_ingress_rule" "tasks_from_alb" {
  description                  = "API port from the load balancer"
  security_group_id            = aws_security_group.tasks.id
  referenced_security_group_id = aws_security_group.alb.id
  ip_protocol                  = "tcp"
  from_port                    = 8000
  to_port                      = 8000
}

# Outbound HTTPS (Anthropic, Stripe, an optional SAM 2 endpoint, AWS APIs) through NAT, and PostgreSQL inside the VPC.
resource "aws_vpc_security_group_egress_rule" "tasks_https" {
  description       = "HTTPS to AWS APIs and providers through NAT"
  security_group_id = aws_security_group.tasks.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
}

resource "aws_vpc_security_group_egress_rule" "tasks_db" {
  description                  = "PostgreSQL"
  security_group_id            = aws_security_group.tasks.id
  referenced_security_group_id = aws_security_group.db.id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
}

resource "aws_ecs_cluster" "main" {
  name = local.name
  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

resource "aws_cloudwatch_log_group" "app" {
  name              = "/${local.name}/app"
  retention_in_days = 400
  kms_key_id        = aws_kms_key.main.arn
}

resource "aws_iam_role" "execution" {
  name = "${local.name}-execution"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "ecs-tasks.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
}

resource "aws_iam_role_policy_attachment" "execution" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role_policy" "execution_secrets" {
  role = aws_iam_role.execution.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "secretsmanager:GetSecretValue", Resource = [aws_secretsmanager_secret.app.arn, aws_secretsmanager_secret.integrations.arn] },
      { Effect = "Allow", Action = "kms:Decrypt", Resource = aws_kms_key.main.arn },
    ]
  })
}

# What the application itself may do: read/write captures, textures, renders and proposals (and their malware-scan
# tags) and send approved email through SES. Nothing else.
resource "aws_iam_role" "task" {
  name = "${local.name}-task"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "ecs-tasks.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
}

resource "aws_iam_role_policy" "task" {
  role = aws_iam_role.task.id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = concat(local.task_statements, local.task_metrics_statements)
  })
}

locals {
  task_statements = [
    {
      Effect   = "Allow"
      Action   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:GetObjectTagging"]
      Resource = "${aws_s3_bucket.documents.arn}/*"
    },
    { Effect = "Allow", Action = ["s3:ListBucket"], Resource = aws_s3_bucket.documents.arn },
    { Effect = "Allow", Action = ["kms:Encrypt", "kms:Decrypt", "kms:GenerateDataKey"], Resource = aws_kms_key.main.arn },
    {
      Effect    = "Allow"
      Action    = ["ses:SendEmail"]
      Resource  = var.ses_identity_arn != "" ? [var.ses_identity_arn, "arn:${data.aws_partition.current.partition}:ses:${var.region}:${data.aws_caller_identity.current.account_id}:configuration-set/*"] : ["arn:${data.aws_partition.current.partition}:ses:${var.region}:${data.aws_caller_identity.current.account_id}:identity/*"]
      Condition = { StringEquals = { "ses:FromAddress" = var.mail_from } }
    },
  ]
  task_metrics_statements = var.enable_managed_prometheus ? [
    { Effect = "Allow", Action = "aps:RemoteWrite", Resource = aws_prometheus_workspace.main[0].arn },
  ] : []
}

locals {
  image = "${aws_ecr_repository.app.repository_url}:${var.image_tag}"

  app_env = {
    FLOORFLOW_ENVIRONMENT              = "production"
    FLOORFLOW_AUTH_MODE                = "alb"
    FLOORFLOW_ALB_ARN                  = aws_lb.main.arn
    FLOORFLOW_AWS_REGION               = var.region
    FLOORFLOW_PUBLIC_BASE_URL          = "https://${var.domain_name}"
    FLOORFLOW_PLATFORM_ADMINS          = var.platform_admins
    FLOORFLOW_LLM_PROVIDER             = "claude"
    FLOORFLOW_LLM_MONTHLY_BUDGET_USD   = tostring(var.llm_monthly_budget_usd)
    FLOORFLOW_APPROVED_AI_VENDORS      = var.approved_ai_vendors
    FLOORFLOW_MAIL_PROVIDER            = "ses"
    FLOORFLOW_MAIL_FROM                = var.mail_from
    FLOORFLOW_BILLING_PROVIDER         = "stripe"
    FLOORFLOW_STRIPE_PRICES            = var.stripe_prices
    FLOORFLOW_SEGMENTER                = var.segmenter
    FLOORFLOW_SAM2_ENDPOINT            = var.sam2_endpoint
    FLOORFLOW_HOMEOWNER_RETENTION_DAYS = tostring(var.homeowner_retention_days)
    FLOORFLOW_DOCUMENT_STORE           = "s3"
    FLOORFLOW_S3_BUCKET                = aws_s3_bucket.documents.id
    FLOORFLOW_S3_KMS_KEY_ID            = aws_kms_key.main.arn
    FLOORFLOW_MALWARE_SCANNER          = "guardduty"
    FLOORFLOW_TIMEZONE                 = var.timezone
    FLOORFLOW_OTEL_EXPORTER_ENDPOINT   = var.otel_exporter_endpoint
    FLOORFLOW_SERVICE_NAME             = local.name
  }
  environment = [for k, v in local.app_env : { name = k, value = v }]

  secret_keys = [
    "FLOORFLOW_DATABASE_URL", "FLOORFLOW_PORTAL_SECRET", "FLOORFLOW_ANTHROPIC_API_KEY", "FLOORFLOW_STRIPE_API_KEY",
    "FLOORFLOW_STRIPE_WEBHOOK_SECRET", "FLOORFLOW_MANAGEMENT_TOKEN",
  ]
  # Optional integrations live in their own secret, so adding them never breaks an existing environment's secret.
  integration_keys = [
    "FLOORFLOW_TEAMS_WEBHOOK_URL", "FLOORFLOW_METRICS_TOKEN", "FLOORFLOW_OTEL_EXPORTER_HEADERS",
  ]
  secrets = concat(
    [for k in local.secret_keys : { name = k, valueFrom = "${aws_secretsmanager_secret.app.arn}:${k}::" }],
    [for k in local.integration_keys : { name = k, valueFrom = "${aws_secretsmanager_secret.integrations.arn}:${k}::" }],
  )

  roles = {
    api        = { command = null, cpu = 1024, memory = 2048, port = true }
    management = { command = ["uvicorn", "floorflow.management:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*", "--no-server-header"], cpu = 256, memory = 512, port = true }
    worker     = { command = ["floorflow-worker"], cpu = 1024, memory = 2048, port = false } # OpenCV floor segmentation and rendering
    scheduler  = { command = var.scheduler_mode == "eventbridge" ? ["floorflow-scheduler", "--once"] : ["floorflow-scheduler"], cpu = 256, memory = 512, port = false }
    migrate    = { command = ["floorflow-migrate", "upgrade"], cpu = 256, memory = 512, port = false }
  }

  health = {
    management = ["CMD", "python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"]
    api        = ["CMD", "python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"]
    worker     = ["CMD", "python", "-c", "import os,sys,time; p=os.environ['FLOORFLOW_HEARTBEAT_FILE']; sys.exit(0 if time.time()-os.path.getmtime(p) < 120 else 1)"]
  }
}

resource "aws_ecs_task_definition" "app" {
  for_each                 = local.roles
  family                   = "${local.name}-${each.key}"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = each.value.cpu
  memory                   = each.value.memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task.arn
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }
  volume {
    name = "tmp"
  }
  container_definitions = jsonencode(concat(
    [merge(
      {
        name                   = each.key
        image                  = local.image
        essential              = true
        readonlyRootFilesystem = true
        user                   = "10001:10001"
        environment            = local.environment
        secrets                = local.secrets
        mountPoints            = [{ sourceVolume = "tmp", containerPath = "/tmp", readOnly = false }]
        linuxParameters        = { capabilities = { drop = ["ALL"] }, initProcessEnabled = true }
        stopTimeout            = 30
        logConfiguration = {
          logDriver = "awslogs"
          options = {
            awslogs-group         = aws_cloudwatch_log_group.app.name
            awslogs-region        = var.region
            awslogs-stream-prefix = each.key
          }
        }
      },
      { for k, v in { command = each.value.command } : k => v if v != null },
      { for k, v in { portMappings = [{ containerPort = 8000, protocol = "tcp" }] } : k => v if each.value.port },
      { for k, v in { healthCheck = lookup(local.health, each.key, null) } : k => { command = v, interval = 30, timeout = 5, retries = 3, startPeriod = 30 } if v != null },
    )],
    # ADOT collector sidecar (API tasks only): scrapes /metrics on localhost and remote-writes to Managed Prometheus.
    each.key == "api" && var.enable_managed_prometheus ? [{
      name                   = "adot"
      image                  = var.adot_image
      essential              = false
      readonlyRootFilesystem = true
      environment            = [{ name = "AOT_CONFIG_CONTENT", value = local.adot_config }]
      secrets                = [{ name = "FLOORFLOW_METRICS_TOKEN", valueFrom = "${aws_secretsmanager_secret.integrations.arn}:FLOORFLOW_METRICS_TOKEN::" }]
      linuxParameters        = { capabilities = { drop = ["ALL"] } }
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = aws_cloudwatch_log_group.app.name
          awslogs-region        = var.region
          awslogs-stream-prefix = "adot"
        }
      }
    }] : []
  ))
}

resource "aws_ecs_service" "api" {
  name                              = "api"
  cluster                           = aws_ecs_cluster.main.id
  task_definition                   = aws_ecs_task_definition.app["api"].arn
  desired_count                     = var.api_count
  launch_type                       = "FARGATE"
  health_check_grace_period_seconds = 60
  enable_execute_command            = false
  propagate_tags                    = "SERVICE"
  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.tasks.id]
    assign_public_ip = false
  }
  load_balancer {
    target_group_arn = aws_lb_target_group.api.arn
    container_name   = "api"
    container_port   = 8000
  }
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
  lifecycle {
    ignore_changes = [task_definition, desired_count] # releases come from the deploy workflow
  }
  depends_on = [aws_lb_listener.https]
}

resource "aws_ecs_service" "management" {
  name                              = "management"
  cluster                           = aws_ecs_cluster.main.id
  task_definition                   = aws_ecs_task_definition.app["management"].arn
  desired_count                     = 1
  launch_type                       = "FARGATE"
  health_check_grace_period_seconds = 60
  enable_execute_command            = false
  propagate_tags                    = "SERVICE"
  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.tasks.id]
    assign_public_ip = false
  }
  load_balancer {
    target_group_arn = aws_lb_target_group.management.arn
    container_name   = "management"
    container_port   = 8000
  }
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
  lifecycle {
    ignore_changes = [task_definition]
  }
  depends_on = [aws_lb_listener_rule.management]
}

resource "aws_ecs_service" "worker" {
  name                   = "worker"
  cluster                = aws_ecs_cluster.main.id
  task_definition        = aws_ecs_task_definition.app["worker"].arn
  desired_count          = var.worker_count
  launch_type            = "FARGATE"
  enable_execute_command = false
  propagate_tags         = "SERVICE"
  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.tasks.id]
    assign_public_ip = false
  }
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
  lifecycle {
    ignore_changes = [task_definition, desired_count]
  }
}

# Exactly one scheduler: it only enqueues idempotent jobs, but one is all that is needed. With
# scheduler_mode = "eventbridge" the service stays at zero tasks (the deploy script still rolls its task
# definition, which EventBridge Scheduler runs every 5 minutes: see ops.tf).
resource "aws_ecs_service" "scheduler" {
  name                               = "scheduler"
  cluster                            = aws_ecs_cluster.main.id
  task_definition                    = aws_ecs_task_definition.app["scheduler"].arn
  desired_count                      = var.scheduler_mode == "service" ? 1 : 0
  launch_type                        = "FARGATE"
  enable_execute_command             = false
  deployment_minimum_healthy_percent = 0
  deployment_maximum_percent         = 100
  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.tasks.id]
    assign_public_ip = false
  }
  lifecycle {
    ignore_changes = [task_definition]
  }
}

resource "aws_appautoscaling_target" "api" {
  service_namespace  = "ecs"
  resource_id        = "service/${aws_ecs_cluster.main.name}/${aws_ecs_service.api.name}"
  scalable_dimension = "ecs:service:DesiredCount"
  min_capacity       = var.api_count
  max_capacity       = var.api_max_count
}

resource "aws_appautoscaling_policy" "api_cpu" {
  name               = "${local.name}-api-cpu"
  policy_type        = "TargetTrackingScaling"
  service_namespace  = aws_appautoscaling_target.api.service_namespace
  resource_id        = aws_appautoscaling_target.api.resource_id
  scalable_dimension = aws_appautoscaling_target.api.scalable_dimension
  target_tracking_scaling_policy_configuration {
    target_value = 60
    predefined_metric_specification {
      predefined_metric_type = "ECSServiceAverageCPUUtilization"
    }
  }
}
