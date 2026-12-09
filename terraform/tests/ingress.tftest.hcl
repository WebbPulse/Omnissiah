mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "123456789012"
    }
  }

  mock_data "aws_partition" {
    defaults = {
      partition = "aws"
    }
  }

  mock_data "aws_iam_policy_document" {
    defaults = {
      json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}"
    }
  }

  mock_resource "aws_iam_openid_connect_provider" {
    defaults = {
      arn = "arn:aws:iam::123456789012:oidc-provider/token.actions.githubusercontent.com"
    }
  }
}

variables {
  environment = "staging"
}

run "webhooks_route_to_the_ingress_lambda" {
  command = plan

  assert {
    condition     = aws_apigatewayv2_route.ingress.route_key == "POST /webhooks/{provider}/{org_id}"
    error_message = "The only route must be POST /webhooks/{provider}/{org_id}."
  }

  assert {
    condition     = aws_apigatewayv2_api.ingress.protocol_type == "HTTP" && aws_apigatewayv2_integration.ingress.payload_format_version == "2.0"
    error_message = "The ingress must be an HTTP API sending payload format 2.0, which the handler parses."
  }

  assert {
    condition     = aws_apigatewayv2_stage.ingress.default_route_settings[0].throttling_rate_limit == 20 && aws_apigatewayv2_stage.ingress.default_route_settings[0].throttling_burst_limit == 50
    error_message = "The stage must throttle every route."
  }

  assert {
    condition     = aws_lambda_function.ingress.function_name == "omnissiah-webhook-ingress" && aws_lambda_function.ingress.handler == "omnissiah.cloud.ingress.entrypoint.handler"
    error_message = "The deploy workflow updates omnissiah-webhook-ingress and the handler path must match the package."
  }

  assert {
    condition     = aws_lambda_function.ingress.architectures == tolist(["arm64"]) && aws_lambda_function.ingress.runtime == "python3.13"
    error_message = "The deploy workflow builds for python3.13 on arm64."
  }

  assert {
    condition     = aws_lambda_function.ingress.environment[0].variables["WEBHOOK_SECRET_PREFIX"] == "/omnissiah/webhooks"
    error_message = "Secrets must be read from /omnissiah/webhooks."
  }
}

run "the_queue_is_fifo_encrypted_and_dead_lettered" {
  command = plan

  assert {
    condition     = aws_sqs_queue.ingress.fifo_queue && aws_sqs_queue.ingress_dead_letter.fifo_queue
    error_message = "The ingress queue and its dead-letter queue must be FIFO."
  }

  assert {
    condition     = aws_sqs_queue.ingress.sqs_managed_sse_enabled && aws_sqs_queue.ingress_dead_letter.sqs_managed_sse_enabled
    error_message = "Both queues must be encrypted at rest at no cost."
  }

  assert {
    condition     = aws_dynamodb_table.ingress_replay.billing_mode == "PAY_PER_REQUEST" && aws_dynamodb_table.ingress_replay.ttl[0].attribute_name == "expires_at"
    error_message = "The replay table must cost nothing at rest and expire claims on expires_at."
  }
}

run "the_ingress_role_grants_only_what_the_handler_calls" {
  command = plan

  assert {
    condition = toset(flatten([
      for statement in data.aws_iam_policy_document.ingress.statement : statement.actions
      ])) == toset([
      "logs:CreateLogStream",
      "logs:PutLogEvents",
      "ssm:GetParameter",
      "dynamodb:DeleteItem",
      "dynamodb:PutItem",
      "sqs:SendMessage",
    ])
    error_message = "The ingress role may only log, read secrets, claim replays and enqueue."
  }

  assert {
    condition     = one([for statement in data.aws_iam_policy_document.ingress.statement : statement.resources if statement.sid == "WebhookSecrets"]) == toset(["arn:aws:ssm:us-west-2:123456789012:parameter/omnissiah/webhooks/*"])
    error_message = "The ingress may read only the webhook secrets."
  }
}

run "production_protects_the_replay_table" {
  command = plan

  variables {
    environment = "production"
  }

  assert {
    condition     = aws_dynamodb_table.ingress_replay.deletion_protection_enabled
    error_message = "Production's replay table must be protected from deletion."
  }
}
