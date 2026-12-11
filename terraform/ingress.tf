locals {
  ingress_name          = "${var.name_prefix}-webhook-ingress"
  ingress_secret_prefix = "/${var.name_prefix}/webhooks"
  ingress_secret_arn    = "arn:${local.partition}:ssm:${var.aws_region}:${local.account_id}:parameter${local.ingress_secret_prefix}/*"

  ingress_bootstrap_handler = <<-PYTHON
    """Placeholder until the deploy workflow ships the real ingress code."""


    def handler(event, context):
        """Refuse every delivery until the real code is deployed."""
        del event, context
        return {"statusCode": 503, "headers": {"content-type": "application/json"}, "body": "{\"message\": \"not deployed\"}"}
  PYTHON
}

data "archive_file" "ingress_bootstrap" {
  type        = "zip"
  output_path = "${path.root}/.terraform/ingress-bootstrap.zip"

  source {
    filename = "omnissiah/__init__.py"
    content  = ""
  }

  source {
    filename = "omnissiah/cloud/__init__.py"
    content  = ""
  }

  source {
    filename = "omnissiah/cloud/ingress/__init__.py"
    content  = ""
  }

  source {
    filename = "omnissiah/cloud/ingress/entrypoint.py"
    content  = local.ingress_bootstrap_handler
  }
}

resource "aws_dynamodb_table" "ingress_replay" {
  #checkov:skip=CKV_AWS_28:Replay keys expire by TTL within minutes and have no value to restore.
  name                        = "${var.name_prefix}-webhook-replay"
  billing_mode                = "PAY_PER_REQUEST"
  hash_key                    = "pk"
  deletion_protection_enabled = var.environment == "production"

  attribute {
    name = "pk"
    type = "S"
  }

  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }
}

resource "aws_sqs_queue" "ingress_dead_letter" {
  name                      = "${var.name_prefix}-ingress-dlq.fifo"
  fifo_queue                = true
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue" "ingress" {
  name                       = "${var.name_prefix}-ingress.fifo"
  fifo_queue                 = true
  message_retention_seconds  = var.ingress_message_retention_seconds
  visibility_timeout_seconds = 120
  sqs_managed_sse_enabled    = true

  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.ingress_dead_letter.arn
    maxReceiveCount     = 5
  })
}

resource "aws_sqs_queue_redrive_allow_policy" "ingress_dead_letter" {
  queue_url = aws_sqs_queue.ingress_dead_letter.id

  redrive_allow_policy = jsonencode({
    redrivePermission = "byQueue"
    sourceQueueArns   = [aws_sqs_queue.ingress.arn]
  })
}

resource "aws_cloudwatch_log_group" "ingress" {
  name              = "/aws/lambda/${local.ingress_name}"
  retention_in_days = var.ingress_log_retention_days
}

data "aws_iam_policy_document" "ingress_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "ingress" {
  name               = local.ingress_name
  description        = "Runs the ${var.name_prefix} webhook ingress Lambda in ${var.environment}."
  assume_role_policy = data.aws_iam_policy_document.ingress_assume.json
}

data "aws_iam_policy_document" "ingress" {
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.ingress.arn}:*"]
  }

  statement {
    sid       = "WebhookSecrets"
    actions   = ["ssm:GetParameter"]
    resources = [local.ingress_secret_arn]
  }

  statement {
    sid       = "ReplayClaims"
    actions   = ["dynamodb:DeleteItem", "dynamodb:PutItem"]
    resources = [aws_dynamodb_table.ingress_replay.arn]
  }

  statement {
    sid       = "Enqueue"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.ingress.arn]
  }
}

resource "aws_iam_role_policy" "ingress" {
  name   = "ingress"
  role   = aws_iam_role.ingress.id
  policy = data.aws_iam_policy_document.ingress.json
}

resource "aws_lambda_function" "ingress" {
  function_name    = local.ingress_name
  description      = "Verifies, normalizes and enqueues GitHub, Linear and Standupless webhooks."
  role             = aws_iam_role.ingress.arn
  runtime          = "python3.13"
  architectures    = ["arm64"]
  handler          = "omnissiah.cloud.ingress.entrypoint.handler"
  filename         = data.archive_file.ingress_bootstrap.output_path
  source_code_hash = data.archive_file.ingress_bootstrap.output_base64sha256
  memory_size      = 256
  timeout          = 10

  environment {
    variables = {
      WEBHOOK_SECRET_PREFIX = local.ingress_secret_prefix
      REPLAY_TABLE          = aws_dynamodb_table.ingress_replay.name
      INGRESS_QUEUE_URL     = aws_sqs_queue.ingress.url
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.ingress.name
  }

  lifecycle {
    ignore_changes = [filename, source_code_hash]
  }

  depends_on = [aws_iam_role_policy.ingress]
}

resource "aws_apigatewayv2_api" "ingress" {
  name          = "${var.name_prefix}-webhooks"
  description   = "Receives ${var.name_prefix} webhooks from GitHub, Linear and Standupless."
  protocol_type = "HTTP"
}

resource "aws_apigatewayv2_integration" "ingress" {
  api_id                 = aws_apigatewayv2_api.ingress.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.ingress.invoke_arn
  payload_format_version = "2.0"
  timeout_milliseconds   = 12000
}

resource "aws_apigatewayv2_route" "ingress" {
  #checkov:skip=CKV_AWS_309:Webhook senders cannot present AWS credentials; the ingress Lambda authenticates every request by its provider signature.
  api_id    = aws_apigatewayv2_api.ingress.id
  route_key = "POST /webhooks/{provider}/{org_id}"
  target    = "integrations/${aws_apigatewayv2_integration.ingress.id}"
}

resource "aws_apigatewayv2_stage" "ingress" {
  #checkov:skip=CKV_AWS_76:The ingress Lambda logs the outcome of every request it receives and throttles show in stage metrics, so an access-log group would duplicate both at extra cost.
  api_id      = aws_apigatewayv2_api.ingress.id
  name        = "$default"
  auto_deploy = true

  default_route_settings {
    throttling_burst_limit = var.ingress_throttle_burst_limit
    throttling_rate_limit  = var.ingress_throttle_rate_limit
  }
}

resource "aws_lambda_permission" "ingress_api" {
  statement_id  = "AllowWebhookApi"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.ingress.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.ingress.execution_arn}/${aws_apigatewayv2_stage.ingress.name}/POST/webhooks/*"
}
