locals {
  github_oidc_host = "token.actions.githubusercontent.com"

  github_deploy_subjects = [
    for prefix in var.github_subject_prefixes : "${prefix}:environment:${var.environment}"
  ]

  partition  = data.aws_partition.current.partition
  account_id = data.aws_caller_identity.current.account_id

  deploy_ecr_repository_arn  = "arn:${local.partition}:ecr:${var.aws_region}:${local.account_id}:repository/${var.name_prefix}-*"
  deploy_lambda_function_arn = "arn:${local.partition}:lambda:${var.aws_region}:${local.account_id}:function:${var.name_prefix}-*"
  deploy_pass_role_arn       = "arn:${local.partition}:iam::${local.account_id}:role/${var.name_prefix}-*"
  deploy_event_source_arn    = "arn:${local.partition}:lambda:${var.aws_region}:${local.account_id}:event-source-mapping:*"
}

resource "aws_iam_openid_connect_provider" "github_actions" {
  url            = "https://${local.github_oidc_host}"
  client_id_list = ["sts.amazonaws.com"]
}

data "aws_iam_policy_document" "github_actions_deploy_trust" {
  statement {
    sid     = "GitHubActionsEnvironment"
    actions = ["sts:AssumeRoleWithWebIdentity"]

    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.github_actions.arn]
    }

    condition {
      test     = "StringEquals"
      variable = "${local.github_oidc_host}:aud"
      values   = ["sts.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "${local.github_oidc_host}:sub"
      values   = local.github_deploy_subjects
    }
  }
}

resource "aws_iam_role" "github_actions_deploy" {
  name                 = "${var.name_prefix}-github-actions-deploy"
  description          = "Assumed by GitHub Actions jobs in the ${var.environment} GitHub Environment to ship ${var.name_prefix} images and code."
  assume_role_policy   = data.aws_iam_policy_document.github_actions_deploy_trust.json
  max_session_duration = 3600
}

data "aws_iam_policy_document" "github_actions_deploy" {
  statement {
    sid       = "EcrAuthorizationToken"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }

  statement {
    sid = "EcrPushPull"
    actions = [
      "ecr:BatchCheckLayerAvailability",
      "ecr:BatchGetImage",
      "ecr:CompleteLayerUpload",
      "ecr:DescribeImages",
      "ecr:DescribeRepositories",
      "ecr:GetDownloadUrlForLayer",
      "ecr:InitiateLayerUpload",
      "ecr:PutImage",
      "ecr:UploadLayerPart",
    ]
    resources = [local.deploy_ecr_repository_arn]
  }

  statement {
    sid = "LambdaCodeDeploy"
    actions = [
      "lambda:GetAlias",
      "lambda:GetFunction",
      "lambda:GetFunctionConfiguration",
      "lambda:InvokeFunction",
      "lambda:PublishVersion",
      "lambda:UpdateAlias",
      "lambda:UpdateFunctionCode",
    ]
    resources = [local.deploy_lambda_function_arn]
  }

  statement {
    sid       = "LambdaEventSourceList"
    actions   = ["lambda:ListEventSourceMappings"]
    resources = ["*"]
  }

  statement {
    sid       = "LambdaEventSourceEnable"
    actions   = ["lambda:UpdateEventSourceMapping"]
    resources = [local.deploy_event_source_arn]

    condition {
      test     = "ArnLike"
      variable = "lambda:FunctionArn"
      values   = [local.deploy_lambda_function_arn]
    }
  }

  statement {
    sid = "EcsTaskDefinitions"
    actions = [
      "ecs:DescribeTaskDefinition",
      "ecs:RegisterTaskDefinition",
    ]
    resources = ["*"]
  }

  statement {
    sid       = "PassTaskRoles"
    actions   = ["iam:PassRole"]
    resources = [local.deploy_pass_role_arn]

    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["ecs-tasks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role_policy" "github_actions_deploy" {
  name   = "deploy"
  role   = aws_iam_role.github_actions_deploy.id
  policy = data.aws_iam_policy_document.github_actions_deploy.json
}

locals {
  deploy_smoke_enabled       = var.environment == "staging"
  deploy_smoke_org_prefix    = "omnissiah-smoke-"
  deploy_smoke_parameter_arn = "arn:${local.partition}:ssm:${var.aws_region}:${local.account_id}:parameter${local.ingress_secret_prefix}/${local.deploy_smoke_org_prefix}*"
}

data "aws_iam_policy_document" "github_actions_deploy_smoke" {
  statement {
    sid = "SmokeSigningSecret"
    actions = [
      "ssm:DeleteParameter",
      "ssm:GetParameter",
      "ssm:PutParameter",
    ]
    resources = [local.deploy_smoke_parameter_arn]
  }

  statement {
    sid       = "SmokeReplayRecord"
    actions   = ["dynamodb:GetItem"]
    resources = [aws_dynamodb_table.ingress_replay.arn]

    condition {
      test     = "ForAllValues:StringLike"
      variable = "dynamodb:LeadingKeys"
      values   = ["${local.deploy_smoke_org_prefix}*"]
    }
  }
}

resource "aws_iam_role_policy" "github_actions_deploy_smoke" {
  count = local.deploy_smoke_enabled ? 1 : 0

  name   = "deploy-smoke"
  role   = aws_iam_role.github_actions_deploy.id
  policy = data.aws_iam_policy_document.github_actions_deploy_smoke.json
}
