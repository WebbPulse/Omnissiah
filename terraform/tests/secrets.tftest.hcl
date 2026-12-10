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
  target          = aws_ssm_parameter.github_app_private_key
  override_during = plan
  values = {
    arn = "arn:aws:ssm:us-west-2:123456789012:parameter/omnissiah/github-app-private-key"
  }
}

override_resource {
  target          = aws_ssm_parameter.tracker_credentials["standupless"]
  override_during = plan
  values = {
    arn = "arn:aws:ssm:us-west-2:123456789012:parameter/omnissiah/trackers/standupless"
  }
}

override_resource {
  target          = aws_ssm_parameter.tracker_credentials["linear"]
  override_during = plan
  values = {
    arn = "arn:aws:ssm:us-west-2:123456789012:parameter/omnissiah/trackers/linear"
  }
}

variables {
  environment = "staging"
}

run "secrets_are_free_tier_secure_string_parameters_under_the_prefix" {
  command = plan

  assert {
    condition     = aws_ssm_parameter.github_app_private_key.name == "/omnissiah/github-app-private-key"
    error_message = "The GitHub App private key lives at /omnissiah/github-app-private-key."
  }

  assert {
    condition     = toset([for parameter in aws_ssm_parameter.tracker_credentials : parameter.name]) == toset(["/omnissiah/trackers/standupless", "/omnissiah/trackers/linear"])
    error_message = "Each tracker's credential lives at /omnissiah/trackers/<kind>."
  }

  assert {
    condition = alltrue([
      for parameter in concat([aws_ssm_parameter.github_app_private_key], values(aws_ssm_parameter.tracker_credentials)) :
      parameter.type == "SecureString" && parameter.tier == "Standard" && parameter.key_id == "alias/aws/ssm"
    ])
    error_message = "Every secret is a standard-tier SecureString encrypted with the AWS managed aws/ssm key, which cost nothing at rest."
  }

  assert {
    condition     = alltrue([for parameter in concat([aws_ssm_parameter.github_app_private_key], values(aws_ssm_parameter.tracker_credentials)) : parameter.value == "unset"])
    error_message = "Terraform seeds only a placeholder; the real values are set out of band."
  }

  assert {
    condition     = output.tracker_credential_parameter_arns == { standupless = "arn:aws:ssm:us-west-2:123456789012:parameter/omnissiah/trackers/standupless", linear = "arn:aws:ssm:us-west-2:123456789012:parameter/omnissiah/trackers/linear" } && output.github_app_private_key_parameter_arn == "arn:aws:ssm:us-west-2:123456789012:parameter/omnissiah/github-app-private-key"
    error_message = "The secret ARNs are published for the agent turn task to consume."
  }
}

run "the_router_reads_only_tracker_credentials" {
  command = plan

  assert {
    condition = toset(flatten([
      for statement in data.aws_iam_policy_document.router_secrets.statement : statement.actions
    ])) == toset(["ssm:GetParameter"])
    error_message = "The router may only read parameters."
  }

  assert {
    condition = alltrue(flatten([
      for document in [data.aws_iam_policy_document.router_secrets, data.aws_iam_policy_document.router_github_app_key] :
      [for statement in document.statement : [for action in statement.actions : !startswith(action, "kms:")]]
    ]))
    error_message = "The router needs no KMS grant: the aws/ssm key policy lets account principals decrypt through SSM."
  }

  assert {
    condition     = one([for statement in data.aws_iam_policy_document.router_secrets.statement : statement.resources if statement.sid == "TrackerCredentials"]) == toset(["arn:aws:ssm:us-west-2:123456789012:parameter/omnissiah/trackers/standupless", "arn:aws:ssm:us-west-2:123456789012:parameter/omnissiah/trackers/linear"])
    error_message = "The router may read exactly the tracker credentials."
  }

  assert {
    condition     = !contains(one([for statement in data.aws_iam_policy_document.router_secrets.statement : statement.resources if statement.sid == "TrackerCredentials"]), aws_ssm_parameter.github_app_private_key.arn)
    error_message = "The tracker credential grant does not cover the GitHub App private key."
  }

  assert {
    condition     = aws_iam_role_policy.router_secrets.role == "omnissiah-router"
    error_message = "The tracker credential grant is attached to the router role."
  }
}

run "the_router_reads_the_github_app_key_to_list_pull_request_files" {
  command = plan

  assert {
    condition     = one(data.aws_iam_policy_document.router_github_app_key.statement).actions == toset(["ssm:GetParameter"]) && one(data.aws_iam_policy_document.router_github_app_key.statement).resources == toset(["arn:aws:ssm:us-west-2:123456789012:parameter/omnissiah/github-app-private-key"])
    error_message = "The router may read exactly the GitHub App private key's parameter."
  }

  assert {
    condition     = aws_iam_role_policy.router_github_app_key.role == "omnissiah-router"
    error_message = "The GitHub App key grant is attached to the router role."
  }

  assert {
    condition     = aws_lambda_function.router.environment[0].variables["GITHUB_APP_PRIVATE_KEY_PARAMETER"] == "/omnissiah/github-app-private-key" && aws_lambda_function.router.environment[0].variables["GITHUB_APP_ID"] == "6113810"
    error_message = "The router is told the App's ID and its key parameter's name."
  }
}

run "the_github_app_id_must_be_an_id_or_client_id" {
  command = plan

  variables {
    github_app_id = "not an id"
  }

  expect_failures = [var.github_app_id]
}
