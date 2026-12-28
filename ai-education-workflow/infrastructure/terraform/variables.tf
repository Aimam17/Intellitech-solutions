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
  description = "Public host name, e.g. learn.lakesideschools.org (DNS points at the ALB: see outputs)"
  type        = string
}

variable "certificate_arn" {
  description = "ACM certificate for domain_name in this region"
  type        = string
}

variable "auth_provider" {
  description = "Teacher and administrator sign-in at the load balancer: \"cognito\" (a Cognito user pool with MFA required and no self sign-up; the default) or \"oidc\" (a school's or district's own identity provider)"
  type        = string
  default     = "cognito"
  validation {
    condition     = contains(["oidc", "cognito"], var.auth_provider)
    error_message = "oidc or cognito."
  }
}

# A school's or district's identity provider for staff sign-in (Google Workspace, Microsoft Entra ID, Clever, ClassLink...), when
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

variable "embedding_provider" {
  description = "Curriculum knowledge base embeddings (pgvector): none (keyword retrieval) or voyage (put EDUFLOW_VOYAGE_API_KEY in the integrations secret)"
  type        = string
  default     = "none"
  validation {
    condition     = contains(["none", "voyage"], var.embedding_provider)
    error_message = "none or voyage."
  }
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
  description = "AI vendors with student-data terms in place (no training, no advertising); others are refused at startup"
  type        = string
  default     = "anthropic,aws-textract,voyage"
}

variable "ocr_provider" {
  description = "Handwriting reader for answer boxes: textract or claude (multimodal; also reads free-form pages)"
  type        = string
  default     = "textract"
  validation {
    condition     = contains(["textract", "claude"], var.ocr_provider)
    error_message = "ocr_provider must be textract or claude."
  }
}

variable "mail_from" {
  description = "Verified SES sender for teacher-approved reports and messages"
  type        = string
}

variable "ses_identity_arn" {
  description = "ARN of the verified SES identity (domain or address) used as the sender; empty allows any identity in the account"
  type        = string
  default     = ""
}

variable "stripe_price_teacher_pro" {
  description = "Stripe price id for Teacher Pro ($19.99/month)"
  type        = string
  default     = ""
}

variable "stripe_price_premium" {
  description = "Stripe price id for Premium ($39.99/month)"
  type        = string
  default     = ""
}

variable "platform_admins" {
  description = "Comma-separated emails allowed to create agencies"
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
  description = "Requests per 5 minutes per IP to /public/ (job pages and applications)"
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
