variable "hcloud_token" {
  type      = string
  sensitive = true
}

variable "cloudflare_api_token" {
  description = "Token with R2 edit permission for the account"
  type        = string
  sensitive   = true
}

variable "cloudflare_account_id" {
  type = string
}

variable "tailscale_auth_key" {
  description = "Pre-authorized, tagged Tailscale auth key for the server"
  type        = string
  sensitive   = true
}

variable "ssh_public_key" {
  type = string
}

variable "admin_ssh_cidrs" {
  description = "Networks allowed to SSH directly. Empty = SSH closed (use Tailscale)."
  type        = list(string)
  default     = []
}

variable "environment" {
  type    = string
  default = "pilot"
}

variable "server_type" {
  description = "4 vCPU / 8 GB / 160 GB SSD (proposal starting size). Check current Hetzner type names and prices."
  type        = string
  default     = "cpx31"
}

variable "location" {
  description = "Hetzner location, e.g. ash (Ashburn), hil (Hillsboro), nbg1, fsn1, hel1"
  type        = string
  default     = "ash"
}

variable "r2_location" {
  type    = string
  default = "enam"
}

variable "repo_url" {
  type    = string
  default = "https://github.com/Aimam17/Intellitech-solutions.git"
}

variable "retain_raw_days" {
  type    = number
  default = 7
}

variable "retain_intermediate_days" {
  type    = number
  default = 2
}

variable "retain_output_days" {
  type    = number
  default = 90
}

variable "retain_backup_days" {
  type    = number
  default = 30
}
