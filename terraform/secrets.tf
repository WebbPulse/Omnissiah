locals {
  secret_parameter_prefix = "/${var.name_prefix}/"
  unset_parameter_value   = "unset"

  tracker_credentials = {
    standupless = "Standupless API token the agents and the router act as, set out of band."
    linear      = "Linear credential the agents and the router act as, set out of band as a JSON object holding either an api_key or an OAuth app's client_id and client_secret."
  }
}

resource "aws_ssm_parameter" "github_app_private_key" {
  name        = "${local.secret_parameter_prefix}github-app-private-key"
  description = "PEM private key of the GitHub App the agents act as, set out of band."
  type        = "SecureString"
  tier        = "Standard"
  key_id      = "alias/aws/ssm"
  value       = local.unset_parameter_value

  lifecycle {
    ignore_changes = [value]
  }
}

resource "aws_ssm_parameter" "tracker_credentials" {
  for_each = local.tracker_credentials

  name        = "${local.secret_parameter_prefix}trackers/${each.key}"
  description = each.value
  type        = "SecureString"
  tier        = "Standard"
  key_id      = "alias/aws/ssm"
  value       = local.unset_parameter_value

  lifecycle {
    ignore_changes = [value]
  }
}

data "aws_iam_policy_document" "router_secrets" {
  statement {
    sid       = "TrackerCredentials"
    actions   = ["ssm:GetParameter"]
    resources = [for parameter in aws_ssm_parameter.tracker_credentials : parameter.arn]
  }
}

resource "aws_iam_role_policy" "router_secrets" {
  name   = "router-secrets"
  role   = aws_iam_role.router.name
  policy = data.aws_iam_policy_document.router_secrets.json
}

data "aws_iam_policy_document" "router_github_app_key" {
  statement {
    sid       = "GitHubAppPrivateKey"
    actions   = ["ssm:GetParameter"]
    resources = [aws_ssm_parameter.github_app_private_key.arn]
  }
}

resource "aws_iam_role_policy" "router_github_app_key" {
  name   = "router-github-app-key"
  role   = aws_iam_role.router.name
  policy = data.aws_iam_policy_document.router_github_app_key.json
}

output "github_app_private_key_parameter_arn" {
  description = "ARN of the SecureString parameter holding the GitHub App private key, encrypted with the AWS managed aws/ssm key. The router and the agent turn task read it with ssm:GetParameter; the key policy of aws/ssm lets them decrypt through SSM without a KMS grant."
  value       = aws_ssm_parameter.github_app_private_key.arn
}

output "tracker_credential_parameter_arns" {
  description = "ARNs of the SecureString parameters holding each tracker's credential, keyed by tracker kind. The router and the agent turn task read them with ssm:GetParameter."
  value       = { for kind, parameter in aws_ssm_parameter.tracker_credentials : kind => parameter.arn }
}
