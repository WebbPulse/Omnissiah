locals {
  secret_parameter_prefix     = "/${var.name_prefix}/"
  secret_parameter_arn_prefix = "arn:${local.partition}:ssm:${var.aws_region}:${local.account_id}:parameter${local.secret_parameter_prefix}"

  github_app_private_key_parameter_name = "${local.secret_parameter_prefix}github-app-private-key"
  github_app_private_key_parameter_arn  = "${local.secret_parameter_arn_prefix}github-app-private-key"

  tracker_kinds = toset(["standupless", "linear"])

  tracker_credential_parameter_names = { for kind in local.tracker_kinds : kind => "${local.secret_parameter_prefix}trackers/${kind}" }
  tracker_credential_parameter_arns  = { for kind in local.tracker_kinds : kind => "${local.secret_parameter_arn_prefix}trackers/${kind}" }
}

removed {
  from = aws_ssm_parameter.github_app_private_key

  lifecycle {
    destroy = false
  }
}

removed {
  from = aws_ssm_parameter.tracker_credentials

  lifecycle {
    destroy = false
  }
}

data "aws_iam_policy_document" "router_secrets" {
  statement {
    sid       = "TrackerCredentials"
    actions   = ["ssm:GetParameter"]
    resources = values(local.tracker_credential_parameter_arns)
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
    resources = [local.github_app_private_key_parameter_arn]
  }
}

resource "aws_iam_role_policy" "router_github_app_key" {
  name   = "router-github-app-key"
  role   = aws_iam_role.router.name
  policy = data.aws_iam_policy_document.router_github_app_key.json
}

output "github_app_private_key_parameter_arn" {
  description = "ARN of the SecureString parameter holding the GitHub App's PEM private key. Terraform does not manage the parameter, so its value never enters state: an operator creates it out of band as a standard-tier SecureString encrypted with the AWS managed aws/ssm key. Only the router reads it, with ssm:GetParameter; the key policy of aws/ssm lets it decrypt through SSM without a KMS grant."
  value       = local.github_app_private_key_parameter_arn
}

output "tracker_credential_parameter_arns" {
  description = "ARNs of the SecureString parameters holding each tracker's credential, keyed by tracker kind: the Standupless API token, and for Linear a JSON object holding either an api_key or an OAuth app's client_id and client_secret. Terraform does not manage the parameters, so their values never enter state: an operator creates each out of band as a standard-tier SecureString encrypted with the AWS managed aws/ssm key. Only the router reads them, with ssm:GetParameter."
  value       = local.tracker_credential_parameter_arns
}
