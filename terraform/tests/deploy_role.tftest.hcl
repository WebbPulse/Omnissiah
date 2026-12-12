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

run "trust_is_pinned_to_the_github_environment" {
  command = plan

  assert {
    condition     = length(data.aws_iam_policy_document.github_actions_deploy_trust.statement) == 1
    error_message = "The deploy role must trust exactly one statement."
  }

  assert {
    condition = toset(flatten([
      for condition in data.aws_iam_policy_document.github_actions_deploy_trust.statement[0].condition :
      condition.values if condition.variable == "token.actions.githubusercontent.com:sub"
      ])) == toset([
      "repo:WebbPulse/Omnissiah:environment:staging",
      "repo:WebbPulse@185014056/Omnissiah@1488201237:environment:staging",
    ])
    error_message = "The deploy role must trust only this repository's staging GitHub Environment."
  }

  assert {
    condition = alltrue([
      for condition in data.aws_iam_policy_document.github_actions_deploy_trust.statement[0].condition :
      condition.test == "StringEquals"
    ])
    error_message = "Trust conditions must match exactly, never with a wildcard test."
  }

  assert {
    condition = toset(flatten([
      for condition in data.aws_iam_policy_document.github_actions_deploy_trust.statement[0].condition :
      condition.values if condition.variable == "token.actions.githubusercontent.com:aud"
    ])) == toset(["sts.amazonaws.com"])
    error_message = "The deploy role must require the STS audience."
  }

  assert {
    condition     = aws_iam_role.github_actions_deploy.max_session_duration == 3600
    error_message = "Deploy sessions must last at most an hour."
  }
}

run "permissions_are_scoped_to_the_name_prefix" {
  command = plan

  assert {
    condition = alltrue([
      for statement in data.aws_iam_policy_document.github_actions_deploy.statement :
      alltrue([for resource in statement.resources : resource != "*"])
      if !contains(["EcrAuthorizationToken", "EcsTaskDefinitions", "LambdaEventSourceList"], statement.sid)
    ])
    error_message = "Only the ECR token, ECS task definition and event source listing statements may use a wildcard resource."
  }

  assert {
    condition = toset(flatten([
      for statement in data.aws_iam_policy_document.github_actions_deploy.statement :
      statement.resources if !contains(["EcrAuthorizationToken", "EcsTaskDefinitions", "LambdaEventSourceList"], statement.sid)
      ])) == toset([
      "arn:aws:ecr:us-west-2:123456789012:repository/omnissiah-*",
      "arn:aws:lambda:us-west-2:123456789012:function:omnissiah-*",
      "arn:aws:iam::123456789012:role/omnissiah-*",
      "arn:aws:lambda:us-west-2:123456789012:event-source-mapping:*",
    ])
    error_message = "Scoped statements must name only this account's omnissiah- resources."
  }

  assert {
    condition = alltrue(flatten([
      for statement in data.aws_iam_policy_document.github_actions_deploy.statement : [
        for action in statement.actions : !startswith(action, "ec2:") && !endswith(action, ":*") && action != "*"
      ]
    ]))
    error_message = "The deploy role must grant no EC2 action and no service-wide wildcard."
  }

  assert {
    condition = alltrue(flatten([
      for statement in data.aws_iam_policy_document.github_actions_deploy.statement : [
        for condition in statement.condition : toset(condition.values) == toset(["ecs-tasks.amazonaws.com"])
      ] if statement.sid == "PassTaskRoles"
    ]))
    error_message = "iam:PassRole must be limited to ECS tasks."
  }

  assert {
    condition = alltrue(flatten([
      for statement in data.aws_iam_policy_document.github_actions_deploy.statement : [
        for condition in statement.condition :
        condition.test == "ArnLike" && condition.variable == "lambda:FunctionArn" && toset(condition.values) == toset(["arn:aws:lambda:us-west-2:123456789012:function:omnissiah-*"])
      ] if statement.sid == "LambdaEventSourceEnable"
    ]))
    error_message = "Event source mappings may be changed only for omnissiah- functions."
  }
}

run "staging_smoke_reaches_only_its_own_org" {
  command = plan

  assert {
    condition     = length(aws_iam_role_policy.github_actions_deploy_smoke) == 1
    error_message = "Staging must grant the post-deploy smoke its policy."
  }

  assert {
    condition = toset(flatten([
      for statement in data.aws_iam_policy_document.github_actions_deploy_smoke.statement :
      statement.resources if statement.sid == "SmokeSigningSecret"
      ])) == toset([
      "arn:aws:ssm:us-west-2:123456789012:parameter/omnissiah/webhooks/omnissiah-smoke-*",
    ])
    error_message = "The smoke may write signing secrets only for its own throwaway orgs."
  }

  assert {
    condition = toset(flatten([
      for statement in data.aws_iam_policy_document.github_actions_deploy_smoke.statement :
      statement.actions
      ])) == toset([
      "ssm:DeleteParameter",
      "ssm:GetParameter",
      "ssm:PutParameter",
      "dynamodb:GetItem",
    ])
    error_message = "The smoke may only write and delete its secret and read a replay record."
  }

  assert {
    condition = alltrue(flatten([
      for statement in data.aws_iam_policy_document.github_actions_deploy_smoke.statement : [
        for condition in statement.condition :
        condition.variable == "dynamodb:LeadingKeys" && toset(condition.values) == toset(["omnissiah-smoke-*"])
      ] if statement.sid == "SmokeReplayRecord"
    ]))
    error_message = "The smoke may read only the replay records of its own throwaway orgs."
  }
}

run "production_grants_no_smoke_policy" {
  command = plan

  variables {
    environment = "production"
  }

  assert {
    condition     = length(aws_iam_role_policy.github_actions_deploy_smoke) == 0
    error_message = "The post-deploy smoke runs on staging only, so production must not grant it."
  }
}

run "production_trusts_only_production" {
  command = plan

  variables {
    environment = "production"
  }

  assert {
    condition = alltrue([
      for subject in local.github_deploy_subjects : endswith(subject, ":environment:production")
    ])
    error_message = "The production role must trust only the production GitHub Environment."
  }
}

run "rejects_an_unknown_environment" {
  command = plan

  variables {
    environment = "dev"
  }

  expect_failures = [var.environment]
}

run "rejects_a_wildcard_subject_prefix" {
  command = plan

  variables {
    github_subject_prefixes = ["repo:WebbPulse/*"]
  }

  expect_failures = [var.github_subject_prefixes]
}

run "rejects_a_malformed_name_prefix" {
  command = plan

  variables {
    name_prefix = "Omnissiah-"
  }

  expect_failures = [var.name_prefix]
}
