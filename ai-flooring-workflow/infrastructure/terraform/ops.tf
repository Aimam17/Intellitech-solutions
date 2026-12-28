# ---------------------------------------------------------------- images
resource "aws_ecr_repository" "app" {
  name                 = local.name
  image_tag_mutability = "IMMUTABLE"
  image_scanning_configuration {
    scan_on_push = true
  }
  encryption_configuration {
    encryption_type = "KMS"
    kms_key         = aws_kms_key.main.arn
  }
}

resource "aws_ecr_lifecycle_policy" "app" {
  repository = aws_ecr_repository.app.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the last 50 images"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 50 }
      action       = { type = "expire" }
    }]
  })
}

# ---------------------------------------------------------------- alerts
resource "aws_sns_topic" "alerts" {
  name              = "${local.name}-alerts"
  kms_master_key_id = "alias/aws/sns"
}

resource "aws_sns_topic_subscription" "email" {
  count     = var.alert_email == "" ? 0 : 1
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

locals {
  alarms = {
    alb-5xx = {
      namespace  = "AWS/ApplicationELB"
      metric     = "HTTPCode_Target_5XX_Count"
      stat       = "Sum"
      threshold  = 10
      compare    = "GreaterThanThreshold"
      dimensions = { LoadBalancer = aws_lb.main.arn_suffix }
    }
    alb-unhealthy = {
      namespace  = "AWS/ApplicationELB"
      metric     = "UnHealthyHostCount"
      stat       = "Maximum"
      threshold  = 0
      compare    = "GreaterThanThreshold"
      dimensions = { LoadBalancer = aws_lb.main.arn_suffix, TargetGroup = aws_lb_target_group.api.arn_suffix }
    }
    db-cpu = {
      namespace  = "AWS/RDS"
      metric     = "CPUUtilization"
      stat       = "Average"
      threshold  = 80
      compare    = "GreaterThanThreshold"
      dimensions = { DBInstanceIdentifier = aws_db_instance.main.identifier }
    }
    db-storage = {
      namespace  = "AWS/RDS"
      metric     = "FreeStorageSpace"
      stat       = "Minimum"
      threshold  = 5368709120
      compare    = "LessThanThreshold"
      dimensions = { DBInstanceIdentifier = aws_db_instance.main.identifier }
    }
    worker-running = {
      namespace  = "ECS/ContainerInsights"
      metric     = "RunningTaskCount"
      stat       = "Minimum"
      threshold  = 1
      compare    = "LessThanThreshold"
      dimensions = { ClusterName = aws_ecs_cluster.main.name, ServiceName = aws_ecs_service.worker.name }
    }
  }
  # Always-on scheduler: alarm when it is not running. EventBridge Scheduler: alarm when it cannot start the task.
  scheduler_alarms = {
    scheduler-running = {
      namespace  = "ECS/ContainerInsights"
      metric     = "RunningTaskCount"
      stat       = "Minimum"
      threshold  = 1
      compare    = "LessThanThreshold"
      dimensions = { ClusterName = aws_ecs_cluster.main.name, ServiceName = aws_ecs_service.scheduler.name }
    }
    scheduler-errors = {
      namespace  = "AWS/Scheduler"
      metric     = "TargetErrorCount"
      stat       = "Sum"
      threshold  = 0
      compare    = "GreaterThanThreshold"
      dimensions = { ScheduleGroup = "default" }
    }
  }
  scheduler_alarm = { for k, v in local.scheduler_alarms : k => v if contains(var.scheduler_mode == "service" ? ["scheduler-running"] : ["scheduler-errors"], k) }
}

resource "aws_cloudwatch_metric_alarm" "platform" {
  for_each            = merge(local.alarms, local.scheduler_alarm)
  alarm_name          = "${local.name}-${each.key}"
  namespace           = each.value.namespace
  metric_name         = each.value.metric
  statistic           = each.value.stat
  dimensions          = each.value.dimensions
  period              = 300
  evaluation_periods  = 2
  threshold           = each.value.threshold
  comparison_operator = each.value.compare
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  ok_actions          = [aws_sns_topic.alerts.arn]
}

# Application errors, failed jobs that reached the dead-letter state, and blocked agent actions.
locals {
  log_alarms = {
    app-errors     = "{ $.level = \"ERROR\" }"
    dead-letter    = "{ $.message = \"*permanently failed*\" }"
    budget-reached = "{ $.message = \"*monthly AI budget*\" }"
  }
}

resource "aws_cloudwatch_log_metric_filter" "app" {
  for_each       = local.log_alarms
  name           = "${local.name}-${each.key}"
  log_group_name = aws_cloudwatch_log_group.app.name
  pattern        = each.value
  metric_transformation {
    name          = each.key
    namespace     = "FloorFlow/${var.environment}"
    value         = "1"
    default_value = "0"
  }
}

resource "aws_cloudwatch_metric_alarm" "app" {
  for_each            = local.log_alarms
  alarm_name          = "${local.name}-${each.key}"
  namespace           = "FloorFlow/${var.environment}"
  metric_name         = each.key
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  depends_on          = [aws_cloudwatch_log_metric_filter.app]
}

# ---------------------------------------------------------------- GitHub Actions deploy role
resource "aws_iam_openid_connect_provider" "github" {
  count           = var.create_github_oidc_provider ? 1 : 0
  url             = "https://token.actions.githubusercontent.com"
  client_id_list  = ["sts.amazonaws.com"]
  thumbprint_list = ["6938fd4d98bab03faadb97b34396831e3780aea1"]
}

data "aws_iam_openid_connect_provider" "github" {
  count = var.create_github_oidc_provider ? 0 : 1
  url   = "https://token.actions.githubusercontent.com"
}

locals {
  github_oidc_arn = var.create_github_oidc_provider ? aws_iam_openid_connect_provider.github[0].arn : data.aws_iam_openid_connect_provider.github[0].arn
}

# Only workflow runs in the protected "floorflow-production" environment of this repository may deploy.
resource "aws_iam_role" "deploy" {
  name = "${local.name}-github-deploy"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = local.github_oidc_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub" = "repo:${var.github_repository}:environment:floorflow-${var.environment}"
        }
      }
    }]
  })
}

resource "aws_iam_role_policy" "deploy" {
  role = aws_iam_role.deploy.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Sid = "EcrAuth", Effect = "Allow", Action = "ecr:GetAuthorizationToken", Resource = "*" },
      {
        Sid      = "EcrPush"
        Effect   = "Allow"
        Action   = ["ecr:BatchCheckLayerAvailability", "ecr:InitiateLayerUpload", "ecr:UploadLayerPart", "ecr:CompleteLayerUpload", "ecr:PutImage", "ecr:BatchGetImage", "ecr:DescribeImages", "ecr:DescribeImageScanFindings"]
        Resource = aws_ecr_repository.app.arn
      },
      { Sid = "EcrKms", Effect = "Allow", Action = ["kms:GenerateDataKey", "kms:Decrypt"], Resource = aws_kms_key.main.arn },
      {
        Sid      = "TaskDefinitions"
        Effect   = "Allow"
        Action   = ["ecs:DescribeTaskDefinition", "ecs:RegisterTaskDefinition"]
        Resource = "*" # these actions do not support resource-level permissions
      },
      {
        Sid      = "Services"
        Effect   = "Allow"
        Action   = ["ecs:UpdateService", "ecs:DescribeServices"]
        Resource = "arn:${data.aws_partition.current.partition}:ecs:${var.region}:${local.account_id}:service/${aws_ecs_cluster.main.name}/*"
      },
      {
        Sid       = "Migrations"
        Effect    = "Allow"
        Action    = ["ecs:RunTask"]
        Resource  = "arn:${data.aws_partition.current.partition}:ecs:${var.region}:${local.account_id}:task-definition/${local.name}-migrate:*"
        Condition = { ArnEquals = { "ecs:cluster" = aws_ecs_cluster.main.arn } }
      },
      {
        Sid      = "WatchTasks"
        Effect   = "Allow"
        Action   = ["ecs:DescribeTasks"]
        Resource = "arn:${data.aws_partition.current.partition}:ecs:${var.region}:${local.account_id}:task/${aws_ecs_cluster.main.name}/*"
      },
      {
        Sid       = "PassRoles"
        Effect    = "Allow"
        Action    = "iam:PassRole"
        Resource  = [aws_iam_role.execution.arn, aws_iam_role.task.arn]
        Condition = { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } }
      },
      { Sid = "Logs", Effect = "Allow", Action = ["logs:GetLogEvents"], Resource = "${aws_cloudwatch_log_group.app.arn}:*" },
    ]
  })
}

# ---------------------------------------------------------------- EventBridge Scheduler (scheduler_mode = "eventbridge")
# Runs the scheduler task once every 5 minutes instead of keeping a service up. Its jobs are idempotent per time
# slot, so a late or repeated run never duplicates work. The target names the task definition family without a
# revision, so each run uses the latest revision the deploy workflow registered.
resource "aws_iam_role" "eventbridge_scheduler" {
  count = var.scheduler_mode == "eventbridge" ? 1 : 0
  name  = "${local.name}-eventbridge-scheduler"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow", Principal = { Service = "scheduler.amazonaws.com" }, Action = "sts:AssumeRole"
      Condition = { StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id } }
    }]
  })
}

resource "aws_iam_role_policy" "eventbridge_scheduler" {
  count = var.scheduler_mode == "eventbridge" ? 1 : 0
  role  = aws_iam_role.eventbridge_scheduler[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow", Action = "ecs:RunTask"
        Resource  = ["${aws_ecs_task_definition.app["scheduler"].arn_without_revision}:*", aws_ecs_task_definition.app["scheduler"].arn_without_revision]
        Condition = { ArnLike = { "ecs:cluster" = aws_ecs_cluster.main.arn } }
      },
      { Effect = "Allow", Action = "iam:PassRole", Resource = [aws_iam_role.execution.arn, aws_iam_role.task.arn] },
    ]
  })
}

resource "aws_scheduler_schedule" "tick" {
  #checkov:skip=CKV_AWS_297:The schedule holds no sensitive data (a task definition name and network ids)
  count                        = var.scheduler_mode == "eventbridge" ? 1 : 0
  name                         = "${local.name}-tick"
  schedule_expression          = "rate(5 minutes)"
  schedule_expression_timezone = var.timezone
  flexible_time_window {
    mode = "OFF"
  }
  target {
    arn      = aws_ecs_cluster.main.arn
    role_arn = aws_iam_role.eventbridge_scheduler[0].arn
    ecs_parameters {
      task_definition_arn = aws_ecs_task_definition.app["scheduler"].arn_without_revision
      launch_type         = "FARGATE"
      task_count          = 1
      network_configuration {
        subnets          = aws_subnet.private[*].id
        security_groups  = [aws_security_group.tasks.id]
        assign_public_ip = false
      }
    }
    retry_policy {
      maximum_retry_attempts       = 2
      maximum_event_age_in_seconds = 240
    }
  }
}

# ---------------------------------------------------------------- Managed Prometheus (enable_managed_prometheus = true)
# The ADOT sidecar in each API task scrapes 127.0.0.1:8000/metrics with the bearer token and remote-writes here.
# Point Amazon Managed Grafana (or any Grafana with SigV4) at the workspace and import monitoring/grafana/floorflow.json.
resource "aws_prometheus_workspace" "main" {
  count = var.enable_managed_prometheus ? 1 : 0
  alias = local.name
  logging_configuration {
    log_group_arn = "${aws_cloudwatch_log_group.prometheus[0].arn}:*"
  }
}

resource "aws_cloudwatch_log_group" "prometheus" {
  count             = var.enable_managed_prometheus ? 1 : 0
  name              = "/aws/prometheus/${local.name}"
  retention_in_days = 90
  kms_key_id        = aws_kms_key.main.arn
}

locals {
  adot_config = var.enable_managed_prometheus ? yamlencode({
    extensions = { sigv4auth = { region = var.region, service = "aps" } }
    receivers = { prometheus = { config = { scrape_configs = [{
      job_name        = "floorflow"
      scrape_interval = "30s"
      metrics_path    = "/metrics"
      authorization   = { credentials = "$${env:FLOORFLOW_METRICS_TOKEN}" }
      static_configs  = [{ targets = ["127.0.0.1:8000"] }]
    }] } } }
    exporters = { prometheusremotewrite = {
      endpoint = "${aws_prometheus_workspace.main[0].prometheus_endpoint}api/v1/remote_write"
      auth     = { authenticator = "sigv4auth" }
    } }
    service = {
      extensions = ["sigv4auth"]
      pipelines  = { metrics = { receivers = ["prometheus"], exporters = ["prometheusremotewrite"] } }
    }
  }) : ""
}
