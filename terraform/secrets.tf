locals {
  secret_prefix = "${var.name_prefix}/"

  tracker_credentials = {
    standupless = "Standupless API token the agents and the router act as, set out of band."
    linear      = "Linear credential the agents and the router act as, set out of band as a JSON object holding either an api_key or an OAuth app's client_id and client_secret."
  }
}

resource "aws_secretsmanager_secret" "github_app_private_key" {
  name        = "${local.secret_prefix}github-app-private-key"
  description = "PEM private key of the GitHub App the agents act as, set out of band."
}

resource "aws_secretsmanager_secret" "tracker_credentials" {
  for_each = local.tracker_credentials

  name        = "${local.secret_prefix}trackers/${each.key}"
  description = each.value
}

data "aws_iam_policy_document" "router_secrets" {
  statement {
    sid       = "TrackerCredentials"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [for secret in aws_secretsmanager_secret.tracker_credentials : secret.arn]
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
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.github_app_private_key.arn]
  }
}

resource "aws_iam_role_policy" "router_github_app_key" {
  name   = "router-github-app-key"
  role   = aws_iam_role.router.name
  policy = data.aws_iam_policy_document.router_github_app_key.json
}

output "github_app_private_key_secret_arn" {
  description = "ARN of the Secrets Manager secret holding the GitHub App private key. The router reads it to list pull requests' files; grant the agent turn task secretsmanager:GetSecretValue on this ARN too."
  value       = aws_secretsmanager_secret.github_app_private_key.arn
}

output "tracker_credential_secret_arns" {
  description = "ARNs of the Secrets Manager secrets holding each tracker's credential, keyed by tracker kind. The router and the agent turn task read them."
  value       = { for kind, secret in aws_secretsmanager_secret.tracker_credentials : kind => secret.arn }
}
