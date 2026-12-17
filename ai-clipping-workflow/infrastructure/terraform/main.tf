# Private media bucket with the proposal's retention rules (section 09):
# raw footage 7 days, intermediates 2 days, outputs 90 days. The MVP control plane itself runs on a VPS
# with Docker Compose; this module only manages storage and a least-privilege policy for it.
# (Cloudflare R2 is S3-compatible: the app works with either; this module targets AWS S3.)

terraform {
  required_version = ">= 1.6"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Project = "clipflow", Environment = var.environment }
  }
}

data "aws_caller_identity" "current" {}

resource "aws_s3_bucket" "media" {
  bucket = "clipflow-${var.environment}-media-${data.aws_caller_identity.current.account_id}"
}

resource "aws_s3_bucket_public_access_block" "media" {
  bucket                  = aws_s3_bucket.media.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "media" {
  bucket = aws_s3_bucket.media.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "media" {
  bucket = aws_s3_bucket.media.id

  rule {
    id     = "raw-footage"
    status = "Enabled"
    filter { prefix = "raw/" }
    expiration { days = var.retain_raw_days }
  }

  rule {
    id     = "intermediates"
    status = "Enabled"
    filter { prefix = "work/" }
    expiration { days = var.retain_intermediate_days }
  }

  rule {
    id     = "outputs"
    status = "Enabled"
    filter { prefix = "out/" }
    expiration { days = var.retain_output_days }
  }

  rule {
    id     = "abort-incomplete-uploads"
    status = "Enabled"
    filter {}
    abort_incomplete_multipart_upload { days_after_initiation = 1 }
  }
}

resource "aws_s3_bucket_policy" "media" {
  bucket = aws_s3_bucket.media.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "DenyInsecureTransport"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource  = [aws_s3_bucket.media.arn, "${aws_s3_bucket.media.arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })
}

# Attach this to the role or user the VPS uses (prefer short-lived credentials via IAM Roles Anywhere or OIDC).
resource "aws_iam_policy" "app" {
  name = "clipflow-${var.environment}-media"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
        Resource = "${aws_s3_bucket.media.arn}/*"
      },
      {
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = aws_s3_bucket.media.arn
      }
    ]
  })
}
