output "AWS_DEPLOY_ROLE_ARN" {
  description = "ARN of the role GitHub Actions jobs in this environment's GitHub Environment assume to deploy. Published as the AWS_DEPLOY_ROLE_ARN Environment variable."
  value       = aws_iam_role.github_actions_deploy.arn
}

output "AWS_REGION" {
  description = "Region this environment deploys into. Published as the AWS_REGION Environment variable."
  value       = var.aws_region
}

output "AWS_ACCOUNT_ID" {
  description = "AWS account this environment deploys into. Published as the AWS_ACCOUNT_ID Environment variable."
  value       = local.account_id
}

output "github_oidc_provider_arn" {
  description = "ARN of the GitHub Actions OIDC identity provider in this account, for any further role GitHub Actions should assume."
  value       = aws_iam_openid_connect_provider.github_actions.arn
}
