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
  description = "t3.small fits the proposal's ~$35/month compute line"
  type        = string
  default     = "t3.small"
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

variable "repo_url" {
  description = "Git URL the host clones the app from"
  type        = string
  default     = "https://github.com/Aimam17/Intellitech-solutions.git"
}
