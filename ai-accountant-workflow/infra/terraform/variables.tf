variable "region" {
  type    = string
  default = "us-east-1"
}

variable "environment" {
  type    = string
  default = "pilot"
}

variable "tenant_slug" {
  description = "Short name of the pilot firm, used in resource names"
  type        = string
}

variable "vpc_cidr" {
  type    = string
  default = "10.40.0.0/16"
}

variable "instance_type" {
  description = "4 GB of memory: ClamAV alone needs about 1.2 GB. t3.small (2 GB) is too small for the hardened stack."
  type        = string
  default     = "t3.medium"
}

variable "disk_gb" {
  type    = number
  default = 30
}

variable "backup_retention_days" {
  type    = number
  default = 35
}

variable "enable_guardduty" {
  description = "Set false if GuardDuty is already enabled for the account by an organization admin"
  type        = bool
  default     = true
}


variable "termination_protection" {
  description = "Protect the host from accidental termination (turn off only to destroy the stack)"
  type        = bool
  default     = true
}

variable "alert_email" {
  description = "Where CloudWatch alarms are emailed (confirm the SNS subscription). Empty = no subscription."
  type        = string
  default     = ""
}

variable "log_retention_days" {
  type    = number
  default = 365
}

variable "audit_retention_days" {
  description = "CloudTrail log retention. IRS Pub. 4557 / FTC Safeguards reviews usually expect years, not months."
  type        = number
  default     = 2555
}

variable "patch_schedule" {
  description = "When Patch Manager installs OS updates (UTC). Sunday 08:00 UTC = early Sunday morning US time."
  type        = string
  default     = "cron(0 8 ? * SUN *)"
}

variable "compose_version" {
  description = "Docker Compose plugin release installed on the host (checksum verified)"
  type        = string
  default     = "v2.32.1"
}

variable "compose_sha256" {
  description = "SHA-256 of docker-compose-linux-x86_64 for compose_version (from the release's .sha256 file)"
  type        = string
  default     = ""
}

variable "github_repository" {
  description = "owner/repo allowed to deploy through GitHub Actions OIDC. Empty = no deploy role."
  type        = string
  default     = "Aimam17/Intellitech-solutions"
}

variable "github_environment" {
  description = "GitHub environment whose jobs may assume the deploy role (give it required reviewers)"
  type        = string
  default     = "production"
}

variable "create_github_oidc_provider" {
  description = "false if the account already has the token.actions.githubusercontent.com OIDC provider"
  type        = bool
  default     = true
}
