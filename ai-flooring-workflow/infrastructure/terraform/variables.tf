variable "region" {
  type    = string
  default = "us-east-1"
}

variable "environment" {
  type    = string
  default = "production"
  validation {
    condition     = can(regex("^[a-z0-9-]{3,20}$", var.environment))
    error_message = "Use 3-20 lowercase letters, digits or dashes."
  }
}

variable "vpc_cidr" {
  type    = string
  default = "10.40.0.0/16"
}

variable "nat_gateways" {
  description = "1 to save cost, 2 for a NAT gateway per availability zone"
  type        = number
  default     = 2
  validation {
    condition     = var.nat_gateways >= 1 && var.nat_gateways <= 2
    error_message = "1 or 2."
  }
}

variable "domain_name" {
  description = "Public host name, e.g. app.floorflow.example (DNS points at the ALB: see outputs)"
  type        = string
}

variable "certificate_arn" {
  description = "ACM certificate for domain_name in this region"
  type        = string
}

variable "auth_provider" {
  description = "Flooring company staff sign-in at the load balancer: \"cognito\" (a Cognito user pool with MFA required and no self sign-up; the default) or \"oidc\" (the company's own identity provider)"
  type        = string
  default     = "cognito"
  validation {
    condition     = contains(["oidc", "cognito"], var.auth_provider)
    error_message = "oidc or cognito."
  }
}

# A company identity provider for staff sign-in (Google Workspace, Microsoft Entra ID, Okta...), when
# auth_provider = "oidc".
variable "oidc_issuer" {
  type    = string
  default = ""
}
variable "oidc_authorization_endpoint" {
  type    = string
  default = ""
}
variable "oidc_token_endpoint" {
  type    = string
  default = ""
}
variable "oidc_user_info_endpoint" {
  type    = string
  default = ""
}
variable "oidc_client_id" {
  type    = string
  default = ""
}

variable "oidc_client_secret" {
  description = "Pass with TF_VAR_oidc_client_secret; never commit it"
  type        = string
  sensitive   = true
  default     = ""
}

variable "enable_cloudfront" {
  description = "Put CloudFront in front of the load balancer (edge TLS, Shield Standard, security headers). The ALB then accepts only CloudFront, verified by a secret origin header."
  type        = bool
  default     = false
}

variable "origin_domain_name" {
  description = "With CloudFront: a host name that resolves to the ALB (e.g. origin.app.example.com); certificate_arn must cover it and domain_name"
  type        = string
  default     = ""
}

variable "cloudfront_certificate_arn" {
  description = "With CloudFront: an ACM certificate for domain_name in us-east-1"
  type        = string
  default     = ""
}

variable "scheduler_mode" {
  description = "\"eventbridge\": EventBridge Scheduler runs a one-shot scheduler task every 5 minutes; \"service\": an always-on scheduler service"
  type        = string
  default     = "eventbridge"
  validation {
    condition     = contains(["eventbridge", "service"], var.scheduler_mode)
    error_message = "eventbridge or service."
  }
}

variable "enable_managed_prometheus" {
  description = "Amazon Managed Service for Prometheus workspace, fed by an ADOT collector sidecar that scrapes the API's /metrics"
  type        = bool
  default     = false
}

variable "adot_image" {
  type    = string
  default = "public.ecr.aws/aws-observability/aws-otel-collector:v0.52.0"
}

variable "segmenter" {
  description = "Floor segmentation for the photo visualizer: classic (OpenCV on the worker, no GPU) or sam2 (a self-hosted SAM 2 endpoint, see docs/visualizer-measurement.md)"
  type        = string
  default     = "classic"
  validation {
    condition     = contains(["classic", "sam2"], var.segmenter)
    error_message = "classic or sam2."
  }
}

variable "sam2_endpoint" {
  description = "HTTPS endpoint of the self-hosted SAM 2 service (only with segmenter = sam2)"
  type        = string
  default     = ""
  validation {
    condition     = var.sam2_endpoint == "" || startswith(var.sam2_endpoint, "https://")
    error_message = "The SAM 2 endpoint must use HTTPS."
  }
}

variable "homeowner_retention_days" {
  description = "Inactive homeowner accounts, photos and plans are deleted after this many days (accepted jobs are kept)"
  type        = number
  default     = 730
}

variable "otel_exporter_endpoint" {
  description = "OTLP/HTTP traces endpoint, e.g. https://us.cloud.langfuse.com/api/public/otel (headers go in the integrations secret). Empty: tracing off."
  type        = string
  default     = ""
}

variable "management_cidrs" {
  description = "Networks allowed to reach the management API (/manage), e.g. the operator's VPN egress"
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

variable "approved_ai_vendors" {
  description = "AI vendors with data terms in place for home images (no training, no advertising); others are refused at startup"
  type        = string
  default     = "anthropic,sam2-self-hosted"
}

variable "mail_from" {
  description = "Verified SES sender for sign-in links, proposals and approved customer messages"
  type        = string
}

variable "ses_identity_arn" {
  description = "ARN of the verified SES identity (domain or address) used as the sender; empty allows any identity in the account"
  type        = string
  default     = ""
}

variable "stripe_prices" {
  description = "Stripe price ids per module for self-serve checkout: measure=price_...,estimate=price_...,crm=price_...,white_label=price_..."
  type        = string
  default     = ""
}

variable "platform_admins" {
  description = "Comma-separated emails allowed to create and verify flooring companies"
  type        = string
}

variable "db_instance_class" {
  type    = string
  default = "db.t4g.medium"
}

variable "db_multi_az" {
  type    = bool
  default = true
}

variable "image_tag" {
  description = "Image for the first apply; later releases come from the deploy workflow"
  type        = string
  default     = "bootstrap"
}

variable "api_count" {
  type    = number
  default = 2
}

variable "api_max_count" {
  type    = number
  default = 6
}

variable "worker_count" {
  type    = number
  default = 2
}

variable "llm_monthly_budget_usd" {
  type    = number
  default = 150
}

variable "timezone" {
  type    = string
  default = "America/New_York"
}

variable "waf_rate_limit" {
  description = "Requests per 5 minutes per IP, all paths"
  type        = number
  default     = 2000
}

variable "waf_public_rate_limit" {
  description = "Requests per 5 minutes per IP to white-label renders and homeowner sign-in"
  type        = number
  default     = 100
}

variable "alert_email" {
  type    = string
  default = ""
}

variable "github_repository" {
  type    = string
  default = "Aimam17/Intellitech-solutions"
}

variable "create_github_oidc_provider" {
  description = "false if the account already has the token.actions.githubusercontent.com provider"
  type        = bool
  default     = false
}
