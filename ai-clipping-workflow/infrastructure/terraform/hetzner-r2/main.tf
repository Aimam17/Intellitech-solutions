# MVP hosting (proposal section 06): one Hetzner Cloud VPS running Docker Compose + Cloudflare R2 for media.
#
# The server accepts HTTP/HTTPS only (Caddy exposes webhooks, GPU-agent and health routes); SSH is closed
# unless you list admin CIDRs. Day-to-day access is over Tailscale. R2 lifecycle rules enforce retention:
# raw 7 days, intermediates 2 days, outputs 90 days, backups 30 days.

terraform {
  required_version = ">= 1.6"
  required_providers {
    hcloud = {
      source  = "hetznercloud/hcloud"
      version = "~> 1.49"
    }
    cloudflare = {
      source  = "cloudflare/cloudflare"
      version = "~> 5.0"
    }
  }
}

provider "hcloud" {
  token = var.hcloud_token
}

provider "cloudflare" {
  api_token = var.cloudflare_api_token
}

locals {
  name = "clipflow-${var.environment}"
  day  = 86400
}

# ---------------------------------------------------------------- server
resource "hcloud_ssh_key" "admin" {
  name       = "${local.name}-admin"
  public_key = var.ssh_public_key
}

resource "hcloud_firewall" "app" {
  name = local.name

  rule {
    description = "HTTP (ACME + redirect)"
    direction   = "in"
    protocol    = "tcp"
    port        = "80"
    source_ips  = ["0.0.0.0/0", "::/0"]
  }

  rule {
    description = "HTTPS (Twitch webhooks, GPU agents, health)"
    direction   = "in"
    protocol    = "tcp"
    port        = "443"
    source_ips  = ["0.0.0.0/0", "::/0"]
  }

  dynamic "rule" {
    for_each = length(var.admin_ssh_cidrs) > 0 ? [1] : []
    content {
      description = "SSH from admin networks only"
      direction   = "in"
      protocol    = "tcp"
      port        = "22"
      source_ips  = var.admin_ssh_cidrs
    }
  }
}

resource "hcloud_server" "app" {
  name         = local.name
  server_type  = var.server_type
  image        = "ubuntu-24.04"
  location     = var.location
  ssh_keys     = [hcloud_ssh_key.admin.id]
  firewall_ids = [hcloud_firewall.app.id]
  backups      = true

  user_data = templatefile("${path.module}/cloud-init.yaml", {
    repo_url           = var.repo_url
    tailscale_auth_key = var.tailscale_auth_key
    ssh_public_key     = var.ssh_public_key
    hostname           = local.name
  })

  public_net {
    ipv4_enabled = true
    ipv6_enabled = true
  }

  lifecycle {
    ignore_changes = [user_data] # cloud-init runs once; later changes deploy through deploy.sh
  }
}

# ---------------------------------------------------------------- object storage
resource "cloudflare_r2_bucket" "media" {
  account_id = var.cloudflare_account_id
  name       = "${local.name}-media"
  location   = var.r2_location
}

resource "cloudflare_r2_bucket_lifecycle" "media" {
  account_id  = var.cloudflare_account_id
  bucket_name = cloudflare_r2_bucket.media.name
  rules = [
    {
      id         = "raw-footage"
      enabled    = true
      conditions = { prefix = "raw/" }
      delete_objects_transition = {
        condition = { type = "Age", max_age = var.retain_raw_days * local.day }
      }
    },
    {
      id         = "intermediates"
      enabled    = true
      conditions = { prefix = "work/" }
      delete_objects_transition = {
        condition = { type = "Age", max_age = var.retain_intermediate_days * local.day }
      }
    },
    {
      id         = "outputs"
      enabled    = true
      conditions = { prefix = "out/" }
      delete_objects_transition = {
        condition = { type = "Age", max_age = var.retain_output_days * local.day }
      }
    },
    {
      id         = "database-backups"
      enabled    = true
      conditions = { prefix = "backups/" }
      delete_objects_transition = {
        condition = { type = "Age", max_age = var.retain_backup_days * local.day }
      }
    },
    {
      id         = "abort-incomplete-uploads"
      enabled    = true
      conditions = { prefix = "" }
      abort_multipart_uploads_transition = {
        condition = { type = "Age", max_age = local.day }
      }
    },
  ]
}
