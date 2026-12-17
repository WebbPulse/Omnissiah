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

  mock_resource "aws_cloudwatch_metric_alarm" {
    defaults = {
      arn = "arn:aws:cloudwatch:us-west-2:123456789012:alarm:omnissiah-mock"
    }
  }
}

variables {
  environment = "production"
}

run "the_status_page_is_named_for_the_account_and_the_deploy_role_can_update_it" {
  command = plan

  assert {
    condition     = local.status_page_name == "omnissiah-status-123456789012"
    error_message = "The page bucket name is global, so it carries the account id like the sessions bucket."
  }

  assert {
    condition     = startswith(module.status_page[0].function_name, "${var.name_prefix}-")
    error_message = "The deploy role may only update functions named <name_prefix>-*, so the generator must match."
  }
}

run "each_component_is_driven_by_existing_alarms" {
  command = plan

  assert {
    condition     = keys(local.status_page_components) == ["turns", "webhooks"]
    error_message = "The page shows webhook ingress and turn scheduling."
  }

  assert {
    condition     = length(local.status_page_components.webhooks.alarm_arns) == 1 && length(local.status_page_components.turns.alarm_arns) == 3
    error_message = "Webhook ingress follows the ingress dead-letter alarm; turn scheduling follows the router errors and the agents and wakes dead-letter alarms."
  }
}

run "the_generator_starts_from_a_placeholder_at_the_shared_handler_path" {
  command = plan

  assert {
    condition     = strcontains(local.status_page_bootstrap_handler, "def handler(event, context):") && strcontains(local.status_page_bootstrap_handler, "503")
    error_message = "The placeholder exposes handler() and refuses operator requests until the real generator is deployed."
  }
}

run "the_page_costs_nothing_at_rest" {
  command = plan

  assert {
    condition     = module.status_page[0].generator_alarm_names == [] && module.status_page[0].refresh_rule_name == "omnissiah-status-123456789012-refresh"
    error_message = "No billed generator alarms; the hourly refresh stays in the Lambda free tier."
  }

  assert {
    condition     = module.status_page[0].handler_environment.STATUS_PAGE_INVALIDATE_ON_CHANGE == "false"
    error_message = "Invalidations past the free tier are billed, so the page relies on its cache max-age instead."
  }
}

run "production_publishes_the_status_page_by_default" {
  command = plan

  assert {
    condition     = length(module.status_page) == 1
    error_message = "Production keeps publishing the status page."
  }

  assert {
    condition     = output.status_page_generator_function_name == "omnissiah-status-123456789012-generator"
    error_message = "The deploy workflow finds the generator by this name on production."
  }
}

run "staging_does_not_publish_the_status_page_by_default" {
  command = plan

  variables {
    environment = "staging"
  }

  assert {
    condition     = length(module.status_page) == 0
    error_message = "Staging must not publish the status page on an ungated CloudFront host (OMNI-482)."
  }

  assert {
    condition     = output.status_page_url == null && output.status_page_generator_function_name == null && output.status_page_operator_endpoint_url == null && output.status_page_operator_policy_json == null
    error_message = "Every status page output is null where the page is not published."
  }
}

run "production_can_turn_the_status_page_off" {
  command = plan

  variables {
    status_page_enabled = false
  }

  assert {
    condition     = length(module.status_page) == 0 && output.status_page_url == null
    error_message = "status_page_enabled = false removes the status page on production too."
  }
}

run "staging_cannot_turn_the_status_page_on" {
  command = plan

  variables {
    environment         = "staging"
    status_page_enabled = true
  }

  expect_failures = [
    var.status_page_enabled,
  ]
}
