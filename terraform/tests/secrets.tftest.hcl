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

variables {
  environment = "staging"
}

run "secrets_are_containers_named_under_the_prefix" {
  command = plan

  assert {
    condition     = aws_secretsmanager_secret.github_app_private_key.name == "omnissiah/github-app-private-key"
    error_message = "The GitHub App private key lives at omnissiah/github-app-private-key."
  }

  assert {
    condition     = toset([for secret in aws_secretsmanager_secret.tracker_credentials : secret.name]) == toset(["omnissiah/trackers/standupless", "omnissiah/trackers/linear"])
    error_message = "Each tracker's credential lives at omnissiah/trackers/<kind>."
  }

  assert {
    condition     = output.tracker_credential_secret_arns == { standupless = "arn:aws:secretsmanager:us-west-2:123456789012:secret:omnissiah/trackers/standupless-AbCdEf", linear = "arn:aws:secretsmanager:us-west-2:123456789012:secret:omnissiah/trackers/linear-AbCdEf" } && output.github_app_private_key_secret_arn == "arn:aws:secretsmanager:us-west-2:123456789012:secret:omnissiah/github-app-private-key-AbCdEf"
    error_message = "The secret ARNs are published for the agent turn task to consume."
  }
}

run "the_router_reads_only_tracker_credentials" {
  command = plan

  assert {
    condition = toset(flatten([
      for statement in data.aws_iam_policy_document.router_secrets.statement : statement.actions
    ])) == toset(["secretsmanager:GetSecretValue"])
    error_message = "The router may only read secret values."
  }

  assert {
    condition     = one([for statement in data.aws_iam_policy_document.router_secrets.statement : statement.resources if statement.sid == "TrackerCredentials"]) == toset(["arn:aws:secretsmanager:us-west-2:123456789012:secret:omnissiah/trackers/standupless-AbCdEf", "arn:aws:secretsmanager:us-west-2:123456789012:secret:omnissiah/trackers/linear-AbCdEf"])
    error_message = "The router may read exactly the tracker credentials."
  }

  assert {
    condition     = !contains(one([for statement in data.aws_iam_policy_document.router_secrets.statement : statement.resources if statement.sid == "TrackerCredentials"]), aws_secretsmanager_secret.github_app_private_key.arn)
    error_message = "The router never reads the GitHub App private key."
  }

  assert {
    condition     = aws_iam_role_policy.router_secrets.role == "omnissiah-router"
    error_message = "The tracker credential grant is attached to the router role."
  }
}
