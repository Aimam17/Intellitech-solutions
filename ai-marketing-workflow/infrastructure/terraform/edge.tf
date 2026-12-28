# ---------------------------------------------------------------- staff sign-in with Cognito (auth_provider = "cognito")
# The default for staff: a user pool with MFA required and no self sign-up. Platform admins create staff users;
# roles per business still come from MktFlow memberships. Prospects and customers never use this pool.
resource "aws_cognito_user_pool" "staff" {
  count                    = var.auth_provider == "cognito" ? 1 : 0
  name                     = local.name
  mfa_configuration        = "ON"
  deletion_protection      = "ACTIVE"
  username_attributes      = ["email"]
  auto_verified_attributes = ["email"]
  software_token_mfa_configuration {
    enabled = true
  }
  admin_create_user_config {
    allow_admin_create_user_only = true
  }
  password_policy {
    minimum_length                   = 14
    require_lowercase                = true
    require_uppercase                = true
    require_numbers                  = true
    require_symbols                  = true
    temporary_password_validity_days = 3
  }
  account_recovery_setting {
    recovery_mechanism {
      name     = "verified_email"
      priority = 1
    }
  }
}

resource "aws_cognito_user_pool_domain" "staff" {
  count        = var.auth_provider == "cognito" ? 1 : 0
  domain       = "${local.name}-${data.aws_caller_identity.current.account_id}"
  user_pool_id = aws_cognito_user_pool.staff[0].id
}

resource "aws_cognito_user_pool_client" "alb" {
  count                                = var.auth_provider == "cognito" ? 1 : 0
  name                                 = "${local.name}-alb"
  user_pool_id                         = aws_cognito_user_pool.staff[0].id
  generate_secret                      = true
  allowed_oauth_flows_user_pool_client = true
  allowed_oauth_flows                  = ["code"]
  allowed_oauth_scopes                 = ["openid", "email"]
  supported_identity_providers         = ["COGNITO"]
  callback_urls                        = ["https://${var.domain_name}/oauth2/idpresponse"]
  prevent_user_existence_errors        = "ENABLED"
}

# ---------------------------------------------------------------- CloudFront (enable_cloudfront = true)
# Edge TLS and Shield Standard in front of the ALB. Nothing is cached (every response is personal or
# authenticated); all viewer headers, cookies and query strings go to the origin so the ALB's sign-in, the portals'
# tokens and the command center's WebSocket work unchanged. The regional WAF on the ALB still inspects every
# request, and its first rule drops anything without this distribution's secret origin header.
resource "random_password" "origin_verify" {
  count   = var.enable_cloudfront ? 1 : 0
  length  = 48
  special = false
}

locals {
  cf_policy = {
    caching_disabled = "4135ea2d-6df8-44a3-9df3-4b5a84be39ad" # Managed-CachingDisabled
    all_viewer       = "216adef6-5c7f-47e4-b989-5492eafa07d3" # Managed-AllViewer
    security_headers = "67f7725c-6f97-4210-82d7-5512b31e9d03" # Managed-SecurityHeadersPolicy
  }
}

resource "aws_cloudfront_distribution" "main" {
  #checkov:skip=CKV_AWS_68:The regional WAF on the ALB inspects every request CloudFront forwards (origin is locked to CloudFront)
  #checkov:skip=CKV_AWS_86:Access logs are kept at the ALB (alb_logs bucket), which sees every request
  #checkov:skip=CKV_AWS_310:Single origin by design; the ALB spans two availability zones
  #checkov:skip=CKV_AWS_374:Prospects visit landing pages from anywhere; a deployment may restrict at WAF if a contract requires it
  #checkov:skip=CKV2_AWS_47:Log4j rules apply to the WAF on the ALB
  #checkov:skip=CKV2_AWS_32:Managed SecurityHeadersPolicy is attached
  count           = var.enable_cloudfront ? 1 : 0
  enabled         = true
  is_ipv6_enabled = true
  comment         = "${local.name} edge"
  aliases         = [var.domain_name]
  http_version    = "http2and3"
  price_class     = "PriceClass_100"

  origin {
    origin_id   = "alb"
    domain_name = var.origin_domain_name
    custom_origin_config {
      http_port                = 80
      https_port               = 443
      origin_protocol_policy   = "https-only"
      origin_ssl_protocols     = ["TLSv1.2"]
      origin_read_timeout      = 60
      origin_keepalive_timeout = 60
    }
    custom_header {
      name  = "X-Origin-Verify"
      value = random_password.origin_verify[0].result
    }
  }

  default_cache_behavior {
    target_origin_id           = "alb"
    viewer_protocol_policy     = "redirect-to-https"
    allowed_methods            = ["DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT"]
    cached_methods             = ["GET", "HEAD"]
    compress                   = true
    cache_policy_id            = local.cf_policy.caching_disabled
    origin_request_policy_id   = local.cf_policy.all_viewer
    response_headers_policy_id = local.cf_policy.security_headers
  }

  restrictions {
    geo_restriction {
      restriction_type = "none"
    }
  }

  viewer_certificate {
    acm_certificate_arn      = var.cloudfront_certificate_arn
    ssl_support_method       = "sni-only"
    minimum_protocol_version = "TLSv1.2_2021"
  }

  lifecycle {
    precondition {
      condition     = var.origin_domain_name != "" && var.cloudfront_certificate_arn != ""
      error_message = "enable_cloudfront needs origin_domain_name and cloudfront_certificate_arn (us-east-1)."
    }
  }
}
