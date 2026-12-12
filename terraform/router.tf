locals {
  router_name        = "${var.name_prefix}-router"
  agent_queue_prefix = var.name_prefix
  agent_queue_arn    = "arn:${local.partition}:sqs:${var.aws_region}:${local.account_id}:${local.agent_queue_prefix}-sme-*"

  router_bootstrap_handler = <<-PYTHON
    """Placeholder until the deploy workflow ships the real router code."""


    def handler(event, context):
        """Fail every record until the real code is deployed."""
        del context
        return {"batchItemFailures": [{"itemIdentifier": r["messageId"]} for r in event.get("Records", [])]}
  PYTHON

  registry_sync_partitions = [for org_id in sort(local.turn_org_ids) : "registry#${org_id}"]

  dead_letter_queues = {
    ingress = aws_sqs_queue.ingress_dead_letter.name
    agents  = aws_sqs_queue.agent_dead_letter.name
    wakes   = aws_sqs_queue.wake_dead_letter.name
  }
}

data "archive_file" "router_bootstrap" {
  type        = "zip"
  output_path = "${path.root}/.terraform/router-bootstrap.zip"

  source {
    filename = "omnissiah/__init__.py"
    content  = ""
  }

  source {
    filename = "omnissiah/cloud/__init__.py"
    content  = ""
  }

  source {
    filename = "omnissiah/cloud/router/__init__.py"
    content  = ""
  }

  source {
    filename = "omnissiah/cloud/router/entrypoint.py"
    content  = local.router_bootstrap_handler
  }
}

resource "aws_s3_bucket" "config" {
  bucket = "${var.name_prefix}-config-${local.account_id}"
}

resource "aws_s3_bucket_ownership_controls" "config" {
  bucket = aws_s3_bucket.config.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_public_access_block" "config" {
  bucket                  = aws_s3_bucket.config.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "config" {
  bucket = aws_s3_bucket.config.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_versioning" "config" {
  bucket = aws_s3_bucket.config.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "config" {
  bucket = aws_s3_bucket.config.id

  rule {
    id     = "expire-old-versions"
    status = "Enabled"

    filter {}

    noncurrent_version_expiration {
      noncurrent_days = 90
    }

    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }

  depends_on = [aws_s3_bucket_versioning.config]
}

resource "aws_sqs_queue" "agent_dead_letter" {
  name                      = "${var.name_prefix}-agent-dlq.fifo"
  fifo_queue                = true
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue" "parked" {
  name                       = "${var.name_prefix}-parked.fifo"
  fifo_queue                 = true
  message_retention_seconds  = 1209600
  visibility_timeout_seconds = 120
  sqs_managed_sse_enabled    = true
}

resource "aws_sqs_queue" "wake_dead_letter" {
  name                      = "${var.name_prefix}-wakes-dlq"
  fifo_queue                = false
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue" "wakes" {
  name                       = "${var.name_prefix}-wakes"
  fifo_queue                 = false
  message_retention_seconds  = 1209600
  visibility_timeout_seconds = 120
  sqs_managed_sse_enabled    = true

  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.wake_dead_letter.arn
    maxReceiveCount     = 5
  })
}

resource "aws_sqs_queue_redrive_allow_policy" "wake_dead_letter" {
  queue_url = aws_sqs_queue.wake_dead_letter.id

  redrive_allow_policy = jsonencode({
    redrivePermission = "byQueue"
    sourceQueueArns   = [aws_sqs_queue.wakes.arn]
  })
}

resource "aws_cloudwatch_log_group" "router" {
  name              = "/aws/lambda/${local.router_name}"
  retention_in_days = var.router_log_retention_days
}

resource "aws_iam_role" "router" {
  name               = local.router_name
  description        = "Runs the ${var.name_prefix} router Lambda in ${var.environment}."
  assume_role_policy = data.aws_iam_policy_document.ingress_assume.json
}

data "aws_iam_policy_document" "router" {
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.router.arn}:*"]
  }

  statement {
    sid       = "RoutingTables"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.config.arn}/orgs/*"]
  }

  statement {
    sid       = "MissingRoutingTables"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.config.arn]
  }

  statement {
    sid = "Consume"
    actions = [
      "sqs:ChangeMessageVisibility",
      "sqs:DeleteMessage",
      "sqs:GetQueueAttributes",
      "sqs:ReceiveMessage",
    ]
    resources = [aws_sqs_queue.ingress.arn, aws_sqs_queue.wakes.arn, aws_sqs_queue.parked.arn]
  }

  statement {
    sid       = "ParkAndSchedule"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.parked.arn, aws_sqs_queue.wakes.arn]
  }

  statement {
    sid = "AgentQueues"
    actions = [
      "sqs:CreateQueue",
      "sqs:GetQueueUrl",
      "sqs:SendMessage",
      "sqs:TagQueue",
    ]
    resources = [local.agent_queue_arn]
  }

  statement {
    sid       = "LaunchTurns"
    actions   = ["ecs:RunTask"]
    resources = [local.turn_task_family_arn]

    condition {
      test     = "ArnEquals"
      variable = "ecs:cluster"
      values   = [aws_ecs_cluster.turns.arn]
    }
  }

  statement {
    sid       = "TagTurns"
    actions   = ["ecs:TagResource"]
    resources = ["arn:${local.partition}:ecs:${var.aws_region}:${local.account_id}:task/${aws_ecs_cluster.turns.name}/*"]

    condition {
      test     = "StringEquals"
      variable = "ecs:CreateAction"
      values   = ["RunTask"]
    }
  }

  statement {
    sid       = "PassTurnRoles"
    actions   = ["iam:PassRole"]
    resources = [aws_iam_role.turn_execution.arn, aws_iam_role.turn_unscoped.arn, "${local.turn_role_arn_prefix}*"]

    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["ecs-tasks.amazonaws.com"]
    }
  }

  statement {
    sid       = "TurnLeasesAndTraffic"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem"]
    resources = [aws_dynamodb_table.expiring["locks"].arn]
  }

  statement {
    sid       = "RegistryGates"
    actions   = ["dynamodb:GetItem"]
    resources = [aws_dynamodb_table.durable["registry"].arn]
  }

  dynamic "statement" {
    for_each = length(local.registry_sync_partitions) > 0 ? [local.registry_sync_partitions] : []

    content {
      sid       = "RegistrySync"
      actions   = ["dynamodb:PutItem", "dynamodb:Query"]
      resources = [aws_dynamodb_table.durable["registry"].arn]

      condition {
        test     = "ForAllValues:StringEquals"
        variable = "dynamodb:LeadingKeys"
        values   = statement.value
      }
    }
  }
}

resource "aws_iam_role_policy" "router" {
  name   = "router"
  role   = aws_iam_role.router.id
  policy = data.aws_iam_policy_document.router.json
}

resource "aws_lambda_function" "router" {
  function_name    = local.router_name
  description      = "Routes ingress changes to each agent's own queue and starts agent turns."
  role             = aws_iam_role.router.arn
  runtime          = "python3.13"
  architectures    = ["arm64"]
  handler          = "omnissiah.cloud.router.entrypoint.handler"
  filename         = data.archive_file.router_bootstrap.output_path
  source_code_hash = data.archive_file.router_bootstrap.output_base64sha256
  memory_size      = 256
  timeout          = 20

  environment {
    variables = {
      ROUTING_BUCKET        = aws_s3_bucket.config.id
      AGENT_QUEUE_PREFIX    = local.agent_queue_prefix
      AGENT_DEAD_LETTER_ARN = aws_sqs_queue.agent_dead_letter.arn
      PARKED_QUEUE_URL      = aws_sqs_queue.parked.url
      PARKED_QUEUE_ARN      = aws_sqs_queue.parked.arn
      WAKE_QUEUE_URL        = aws_sqs_queue.wakes.url
      WAKE_QUEUE_ARN        = aws_sqs_queue.wakes.arn
      TURN_CLUSTER          = aws_ecs_cluster.turns.arn
      TURN_TASK_FAMILY      = local.turn_name
      TURN_CONTAINER        = local.turn_container
      TURN_ROLE_PREFIX      = local.turn_role_arn_prefix
      TURN_SUBNETS          = join(",", data.aws_subnets.default.ids)
      TURN_SECURITY_GROUP   = aws_security_group.turns.id
      TURN_ORG_IDS          = length(aws_ecs_task_definition.turn) > 0 ? join(",", sort(local.turn_org_ids)) : ""
      LOCK_TABLE            = aws_dynamodb_table.expiring["locks"].name
      REGISTRY_TABLE        = aws_dynamodb_table.durable["registry"].name
      REGISTRY_SYNC_ORG_IDS = join(",", sort(local.turn_org_ids))

      OMNISSIAH_MODEL_INVOCATION_ENABLED = tostring(var.model_invocation_enabled)

      GITHUB_APP_ID                    = var.github_app_id
      GITHUB_APP_PRIVATE_KEY_PARAMETER = aws_ssm_parameter.github_app_private_key.name

      STANDUPLESS_PARAMETER = aws_ssm_parameter.tracker_credentials["standupless"].name
      LINEAR_PARAMETER      = aws_ssm_parameter.tracker_credentials["linear"].name
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.router.name
  }

  lifecycle {
    ignore_changes = [filename, source_code_hash]
  }

  depends_on = [aws_iam_role_policy.router]
}

resource "aws_lambda_event_source_mapping" "router_ingress" {
  event_source_arn        = aws_sqs_queue.ingress.arn
  function_name           = aws_lambda_function.router.arn
  batch_size              = 10
  function_response_types = ["ReportBatchItemFailures"]
  enabled                 = false

  lifecycle {
    ignore_changes = [enabled]
  }
}

resource "aws_lambda_event_source_mapping" "router_wakes" {
  event_source_arn        = aws_sqs_queue.wakes.arn
  function_name           = aws_lambda_function.router.arn
  batch_size              = 10
  function_response_types = ["ReportBatchItemFailures"]
  enabled                 = false

  lifecycle {
    ignore_changes = [enabled]
  }
}

resource "aws_lambda_event_source_mapping" "router_parked" {
  event_source_arn        = aws_sqs_queue.parked.arn
  function_name           = aws_lambda_function.router.arn
  batch_size              = 10
  function_response_types = ["ReportBatchItemFailures"]
  enabled                 = false

  lifecycle {
    ignore_changes = [enabled]
  }
}

resource "aws_cloudwatch_event_rule" "registry_sync" {
  count = length(local.turn_org_ids) > 0 ? 1 : 0

  name                = "${local.router_name}-registry-sync"
  description         = "Syncs each turn org's SME registry with its tracker and manifest through the router."
  schedule_expression = var.registry_sync_schedule
}

resource "aws_cloudwatch_event_target" "registry_sync" {
  count = length(aws_cloudwatch_event_rule.registry_sync)

  rule  = aws_cloudwatch_event_rule.registry_sync[0].name
  arn   = aws_lambda_function.router.arn
  input = jsonencode({ omnissiah = "registry-sync" })

  retry_policy {
    maximum_event_age_in_seconds = 300
    maximum_retry_attempts       = 0
  }
}

resource "aws_lambda_permission" "registry_sync" {
  count = length(aws_cloudwatch_event_rule.registry_sync)

  statement_id  = "RegistrySyncSchedule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.router.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.registry_sync[0].arn
}

resource "aws_sns_topic" "alarms" {
  name              = "${var.name_prefix}-alarms"
  kms_master_key_id = "alias/aws/sns"
}

resource "aws_cloudwatch_metric_alarm" "dead_letters" {
  for_each = local.dead_letter_queues

  alarm_name          = "${each.value}-not-empty"
  alarm_description   = "A message reached the ${each.key} dead-letter queue ${each.value}; inspect it and redrive or discard it."
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
  ok_actions          = [aws_sns_topic.alarms.arn]

  dimensions = {
    QueueName = each.value
  }
}

resource "aws_cloudwatch_metric_alarm" "router_errors" {
  alarm_name          = "${local.router_name}-errors"
  alarm_description   = "The router Lambda raised instead of reporting failed records."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
  ok_actions          = [aws_sns_topic.alarms.arn]

  dimensions = {
    FunctionName = aws_lambda_function.router.function_name
  }
}
