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
  description = "Public host name, e.g. app.summittalent.com (DNS points at the ALB: see outputs)"
  type        = string
}

variable "certificate_arn" {
  description = "ACM certificate for domain_name in this region"
  type        = string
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
  description = "Requests per 5 minutes per IP to /d/ (customer downloads)"
  type        = number
  default     = 300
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

variable "shopify_shop" {
  description = "your-store.myshopify.com"
  type        = string
}

variable "elevenlabs_voice_id" {
  description = "Licensed narration voice"
  type        = string
}

variable "mail_domain" {
  description = "Domain that sends download emails (verified in SES), e.g. moonbeambooks.com"
  type        = string
}

variable "mail_from" {
  description = "From header for customer email, e.g. Moonbeam Books <books@moonbeambooks.com>"
  type        = string
}

variable "story_budget_usd" {
  type    = number
  default = 105
}

variable "ad_monthly_cap_usd" {
  type    = number
  default = 500
}
