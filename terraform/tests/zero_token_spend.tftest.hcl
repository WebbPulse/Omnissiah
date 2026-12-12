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

  mock_data "aws_vpc" {
    defaults = {
      id = "vpc-0123456789abcdef0"
    }
  }

  mock_data "aws_subnets" {
    defaults = {
      ids = ["subnet-0aaaaaaaaaaaaaaaa", "subnet-0bbbbbbbbbbbbbbbb"]
    }
  }

  mock_resource "aws_iam_openid_connect_provider" {
    defaults = {
      arn = "arn:aws:iam::123456789012:oidc-provider/token.actions.githubusercontent.com"
    }
  }

  mock_resource "aws_ecs_cluster" {
    defaults = {
      arn = "arn:aws:ecs:us-west-2:123456789012:cluster/omnissiah-turn"
    }
  }

  mock_resource "aws_iam_role" {
    defaults = {
      arn = "arn:aws:iam::123456789012:role/omnissiah-turn-execution"
    }
  }
}

override_resource {
  target          = aws_s3_bucket.sessions
  override_during = plan
  values = {
    id  = "omnissiah-sessions-123456789012"
    arn = "arn:aws:s3:::omnissiah-sessions-123456789012"
  }
}

override_resource {
  target          = aws_ecr_repository.turn_runtime
  override_during = plan
  values = {
    arn            = "arn:aws:ecr:us-west-2:123456789012:repository/omnissiah-turn-runtime"
    repository_url = "123456789012.dkr.ecr.us-west-2.amazonaws.com/omnissiah-turn-runtime"
  }
}


override_resource {
  target          = aws_secretsmanager_secret.github_app_private_key
  override_during = plan
  values = {
    arn = "arn:aws:secretsmanager:us-west-2:123456789012:secret:omnissiah/github-app-private-key-AbCdEf"
  }
}

override_resource {
  target          = aws_secretsmanager_secret.tracker_credentials["standupless"]
  override_during = plan
  values = {
    arn = "arn:aws:secretsmanager:us-west-2:123456789012:secret:omnissiah/trackers/standupless-AbCdEf"
  }
}

override_resource {
  target          = aws_secretsmanager_secret.tracker_credentials["linear"]
  override_during = plan
  values = {
    arn = "arn:aws:secretsmanager:us-west-2:123456789012:secret:omnissiah/trackers/linear-AbCdEf"
  }
}

override_resource {
  target          = aws_iam_role.turn_model
  override_during = plan
  values = {
    arn = "arn:aws:iam::123456789012:role/omnissiah-turn-model"
  }
}

override_resource {
  target          = aws_s3_bucket.config
  override_during = plan
  values = {
    id  = "omnissiah-config-123456789012"
    arn = "arn:aws:s3:::omnissiah-config-123456789012"
  }
}

override_resource {
  target          = aws_dynamodb_table.durable["registry"]
  override_during = plan
  values = {
    arn = "arn:aws:dynamodb:us-west-2:123456789012:table/omnissiah-registry"
  }
}

override_resource {
  target          = aws_cloudwatch_log_group.turns
  override_during = plan
  values = {
    name = "/ecs/omnissiah-turn"
  }
}

variables {
  environment = "staging"
}

run "model_invocation_is_off_by_default" {
  command = plan

  variables {
    turn_image_digest = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
  }

  assert {
    condition     = aws_lambda_function.router.environment[0].variables["OMNISSIAH_MODEL_INVOCATION_ENABLED"] == "false"
    error_message = "The router must start no turns unless model invocation is turned on."
  }

  assert {
    condition     = one([for env in jsondecode(aws_ecs_task_definition.turn[0].container_definitions)[0].environment : env.value if env.name == "OMNISSIAH_MODEL_INVOCATION_ENABLED"]) == "false"
    error_message = "The turn task must call no model unless model invocation is turned on."
  }
}

run "model_invocation_turns_on_only_when_asked" {
  command = plan

  variables {
    turn_image_digest        = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    model_invocation_enabled = true
  }

  assert {
    condition     = aws_lambda_function.router.environment[0].variables["OMNISSIAH_MODEL_INVOCATION_ENABLED"] == "true"
    error_message = "Turning model invocation on reaches the router."
  }

  assert {
    condition     = one([for env in jsondecode(aws_ecs_task_definition.turn[0].container_definitions)[0].environment : env.value if env.name == "OMNISSIAH_MODEL_INVOCATION_ENABLED"]) == "true"
    error_message = "Turning model invocation on reaches the turn task."
  }
}

run "github_actions_roles_cannot_invoke_models" {
  command = plan

  assert {
    condition = alltrue(flatten([
      for statement in data.aws_iam_policy_document.github_actions_deploy.statement : [
        for action in statement.actions : !can(regex("^(\\*|bedrock:.*|bedrock-runtime:.*)$", lower(action)))
      ]
    ]))
    error_message = "The deploy role GitHub Actions CI, deploy and e2e jobs assume must hold no Bedrock action, so no workflow can spend model tokens."
  }

  assert {
    condition     = alltrue([for statement in data.aws_iam_policy_document.github_actions_deploy.statement : length(coalesce(statement.not_actions, [])) == 0])
    error_message = "The deploy role must not grant by NotAction, which would include Bedrock."
  }
}

run "bedrock_budget_alerts_the_account_owner" {
  command = plan

  variables {
    budget_alert_email = "owner@example.com"
  }

  assert {
    condition     = aws_budgets_budget.bedrock.budget_type == "COST" && aws_budgets_budget.bedrock.time_unit == "MONTHLY" && aws_budgets_budget.bedrock.limit_amount == "5.00" && aws_budgets_budget.bedrock.limit_unit == "USD"
    error_message = "The Bedrock budget is a monthly $5 cost budget by default."
  }

  assert {
    condition     = one([for filter in aws_budgets_budget.bedrock.cost_filter : filter.values if filter.name == "Service"]) == tolist(["Amazon Bedrock"])
    error_message = "The budget counts only Amazon Bedrock spend."
  }

  assert {
    condition = toset([for notification in aws_budgets_budget.bedrock.notification : "${notification.notification_type}:${notification.threshold}:${join(",", notification.subscriber_email_addresses)}"]) == toset([
      "ACTUAL:80:owner@example.com",
      "FORECASTED:100:owner@example.com",
    ])
    error_message = "The owner is emailed at 80% of actual and 100% of forecast Bedrock spend."
  }
}

run "bedrock_budget_without_an_email_still_exists" {
  command = plan

  assert {
    condition     = length(aws_budgets_budget.bedrock.notification) == 0 && aws_budgets_budget.bedrock.name == "omnissiah-bedrock-monthly"
    error_message = "Without an owner email the budget still tracks Bedrock spend, with no notifications."
  }
}

run "budget_alert_email_must_be_an_address" {
  command = plan

  variables {
    budget_alert_email = "not-an-email"
  }

  expect_failures = [var.budget_alert_email]
}
