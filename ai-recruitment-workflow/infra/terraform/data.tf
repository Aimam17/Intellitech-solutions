# ---------------------------------------------------------------- database
resource "random_password" "db" {
  length  = 40
  special = false
}

resource "random_password" "portal" {
  length  = 64
  special = false
}

resource "aws_db_subnet_group" "main" {
  name       = local.name
  subnet_ids = aws_subnet.private[*].id
}

resource "aws_security_group" "db" {
  name        = "${local.name}-db"
  description = "PostgreSQL from application tasks only"
  vpc_id      = aws_vpc.main.id
}

resource "aws_vpc_security_group_ingress_rule" "db_from_tasks" {
  description                  = "PostgreSQL from application tasks"
  security_group_id            = aws_security_group.db.id
  referenced_security_group_id = aws_security_group.tasks.id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
}

resource "aws_db_parameter_group" "main" {
  name   = local.name
  family = "postgres16"
  parameter {
    name  = "rds.force_ssl"
    value = "1"
  }
  parameter {
    name  = "log_min_duration_statement"
    value = "2000"
  }
}

resource "aws_db_instance" "main" {
  identifier                          = local.name
  engine                              = "postgres"
  engine_version                      = "16"
  instance_class                      = var.db_instance_class
  allocated_storage                   = 50
  max_allocated_storage               = 500
  storage_type                        = "gp3"
  storage_encrypted                   = true
  kms_key_id                          = aws_kms_key.main.arn
  db_name                             = "recruitops"
  username                            = "recruitops"
  password                            = random_password.db.result
  db_subnet_group_name                = aws_db_subnet_group.main.name
  vpc_security_group_ids              = [aws_security_group.db.id]
  parameter_group_name                = aws_db_parameter_group.main.name
  multi_az                            = var.db_multi_az
  publicly_accessible                 = false
  backup_retention_period             = 35
  copy_tags_to_snapshot               = true
  deletion_protection                 = true
  skip_final_snapshot                 = false
  final_snapshot_identifier           = "${local.name}-final"
  auto_minor_version_upgrade          = true
  enabled_cloudwatch_logs_exports     = ["postgresql"]
  performance_insights_enabled        = true
  performance_insights_kms_key_id     = aws_kms_key.main.arn
  iam_database_authentication_enabled = true # available for operators; the application uses its generated password
  monitoring_interval                 = 60
  monitoring_role_arn                 = aws_iam_role.rds_monitoring.arn
}

resource "aws_iam_role" "rds_monitoring" {
  name = "${local.name}-rds-monitoring"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "monitoring.rds.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
}

resource "aws_iam_role_policy_attachment" "rds_monitoring" {
  role       = aws_iam_role.rds_monitoring.name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/service-role/AmazonRDSEnhancedMonitoringRole"
}

# ---------------------------------------------------------------- secrets
# Values set here are generated (database URL, portal HMAC key). Third-party keys are placeholders: put the real
# values in with `aws secretsmanager put-secret-value` (docs/deployment.md). Terraform ignores later changes.
resource "aws_secretsmanager_secret" "app" {
  #checkov:skip=CKV2_AWS_57:Holds third-party API keys rotated at each provider; see docs/deployment.md (rotation runbook)
  name                    = "${local.name}/app"
  kms_key_id              = aws_kms_key.main.arn
  recovery_window_in_days = 30
}

resource "aws_secretsmanager_secret_version" "app" {
  secret_id = aws_secretsmanager_secret.app.id
  secret_string = jsonencode({
    RECRUITOPS_DATABASE_URL           = "postgresql+psycopg://recruitops:${random_password.db.result}@${aws_db_instance.main.address}:5432/recruitops?sslmode=require"
    RECRUITOPS_PORTAL_SECRET          = random_password.portal.result
    RECRUITOPS_ANTHROPIC_API_KEY      = "set-me"
    RECRUITOPS_STRIPE_API_KEY         = "set-me"
    RECRUITOPS_STRIPE_WEBHOOK_SECRET  = "set-me"
    RECRUITOPS_STRIPE_PRICES          = "{}"
    RECRUITOPS_GOOGLE_TOKENS          = "{}"
    RECRUITOPS_GREENHOUSE_CREDENTIALS = "{}"
  })
  lifecycle {
    ignore_changes = [secret_string]
  }
}

resource "random_password" "metrics" {
  length  = 40
  special = false
}

# Optional integrations (Teams alerts, Prometheus scrape token, Voyage embeddings, OpenTelemetry/Langfuse headers,
# Lever and Bullhorn credentials keyed by employer id, Twilio for text reminders). Empty values leave the integration off.
resource "aws_secretsmanager_secret" "integrations" {
  #checkov:skip=CKV2_AWS_57:Holds third-party webhook and API keys rotated at each provider
  name                    = "${local.name}/integrations"
  kms_key_id              = aws_kms_key.main.arn
  recovery_window_in_days = 30
}

resource "aws_secretsmanager_secret_version" "integrations" {
  secret_id = aws_secretsmanager_secret.integrations.id
  secret_string = jsonencode({
    RECRUITOPS_TEAMS_WEBHOOK_URL     = ""
    RECRUITOPS_METRICS_TOKEN         = random_password.metrics.result
    RECRUITOPS_VOYAGE_API_KEY        = ""
    RECRUITOPS_OTEL_EXPORTER_HEADERS = ""
    RECRUITOPS_LEVER_CREDENTIALS     = "{}"
    RECRUITOPS_BULLHORN_CREDENTIALS  = "{}"
    RECRUITOPS_TWILIO_ACCOUNT_SID    = ""
    RECRUITOPS_TWILIO_AUTH_TOKEN     = ""
    RECRUITOPS_TWILIO_FROM_NUMBER    = ""
  })
  lifecycle {
    ignore_changes = [secret_string]
  }
}

# ---------------------------------------------------------------- documents
resource "aws_s3_bucket" "documents" {
  #checkov:skip=CKV_AWS_18:Object access is recorded by CloudTrail S3 data events and the application audit log
  #checkov:skip=CKV2_AWS_62:New objects are routed to GuardDuty Malware Protection through EventBridge
  #checkov:skip=CKV_AWS_144:Candidate documents stay in one region (data residency); versioning and backups cover recovery
  bucket        = "${local.name}-documents-${local.account_id}"
  force_destroy = false
}

resource "aws_s3_bucket_public_access_block" "documents" {
  bucket                  = aws_s3_bucket.documents.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "documents" {
  bucket = aws_s3_bucket.documents.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_versioning" "documents" {
  bucket = aws_s3_bucket.documents.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "documents" {
  bucket = aws_s3_bucket.documents.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm     = "aws:kms"
      kms_master_key_id = aws_kms_key.main.arn
    }
    bucket_key_enabled = true
  }
}

# Deleted candidates' files must actually go: old versions expire shortly after deletion.
resource "aws_s3_bucket_lifecycle_configuration" "documents" {
  bucket = aws_s3_bucket.documents.id
  rule {
    id     = "expire-noncurrent"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = 7
    }
    expiration {
      expired_object_delete_marker = true
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}

resource "aws_s3_bucket_policy" "documents" {
  bucket = aws_s3_bucket.documents.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "TLSOnly"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource  = [aws_s3_bucket.documents.arn, "${aws_s3_bucket.documents.arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })
}

# GuardDuty Malware Protection for S3 scans each new object and tags it GuardDutyMalwareScanStatus; the worker
# waits for NO_THREATS_FOUND before extracting text (RECRUITOPS_MALWARE_SCANNER=guardduty).
resource "aws_iam_role" "malware" {
  name = "${local.name}-guardduty-malware"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "malware-protection-plan.guardduty.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy" "malware" {
  role = aws_iam_role.malware.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "Events"
        Effect    = "Allow"
        Action    = ["events:PutRule", "events:DeleteRule", "events:PutTargets", "events:RemoveTargets", "events:DescribeRule", "events:ListTargetsByRule"]
        Resource  = "arn:${data.aws_partition.current.partition}:events:${var.region}:${local.account_id}:rule/DO-NOT-DELETE-AmazonGuardDutyMalwareProtectionS3*"
        Condition = { StringLike = { "events:ManagedBy" = "malware-protection-plan.guardduty.amazonaws.com" } }
      },
      {
        Sid      = "Bucket"
        Effect   = "Allow"
        Action   = ["s3:PutBucketNotification", "s3:GetBucketNotification", "s3:ListBucket"]
        Resource = aws_s3_bucket.documents.arn
      },
      {
        Sid      = "Objects"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:GetObjectVersion", "s3:GetObjectTagging", "s3:GetObjectVersionTagging", "s3:PutObjectTagging", "s3:PutObjectVersionTagging"]
        Resource = "${aws_s3_bucket.documents.arn}/*"
      },
      {
        Sid      = "Validation"
        Effect   = "Allow"
        Action   = ["s3:PutObject"]
        Resource = "${aws_s3_bucket.documents.arn}/malware-protection-resource-validation-object"
      },
      {
        Sid       = "Kms"
        Effect    = "Allow"
        Action    = ["kms:GenerateDataKey", "kms:Decrypt"]
        Resource  = aws_kms_key.main.arn
        Condition = { StringLike = { "kms:ViaService" = "s3.*.amazonaws.com" } }
      },
    ]
  })
}

resource "aws_guardduty_malware_protection_plan" "documents" {
  role = aws_iam_role.malware.arn
  protected_resource {
    s3_bucket {
      bucket_name = aws_s3_bucket.documents.id
    }
  }
  actions {
    tagging {
      status = "ENABLED"
    }
  }
  depends_on = [aws_iam_role_policy.malware]
}
