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

output "webhook_url_template" {
  description = "URL each provider's webhook is pointed at, with <provider> one of github, linear or standupless and <org_id> the org."
  value       = "${aws_apigatewayv2_stage.ingress.invoke_url}webhooks/<provider>/<org_id>"
}

output "webhook_secret_parameter_prefix" {
  description = "Parameter Store path under which each org's webhook secret is stored as a SecureString at <prefix>/<org_id>/<provider>."
  value       = local.ingress_secret_prefix
}

output "ingress_queue_url" {
  description = "URL of the FIFO queue the webhook ingress enqueues normalized changes on, for the router."
  value       = aws_sqs_queue.ingress.url
}

output "ingress_queue_arn" {
  description = "ARN of the FIFO queue the webhook ingress enqueues normalized changes on."
  value       = aws_sqs_queue.ingress.arn
}

output "ingress_function_name" {
  description = "Name of the webhook ingress Lambda function the deploy workflow updates."
  value       = aws_lambda_function.ingress.function_name
}

output "routing_bucket" {
  description = "Config bucket that holds each org's routing table at orgs/<org_id>/routing.json."
  value       = aws_s3_bucket.config.id
}

output "router_function_name" {
  description = "Name of the router Lambda function the deploy workflow updates and whose queue mappings it enables."
  value       = aws_lambda_function.router.function_name
}

output "parked_queue_url" {
  description = "URL of the FIFO queue where changes wait until the router can route them with a tracker read."
  value       = aws_sqs_queue.parked.url
}

output "agent_dead_letter_queue_arn" {
  description = "ARN of the FIFO dead-letter queue every agent queue redrives to."
  value       = aws_sqs_queue.agent_dead_letter.arn
}

output "alarm_topic_arn" {
  description = "ARN of the SNS topic the dead-letter and router alarms notify; subscribe to it to be told."
  value       = aws_sns_topic.alarms.arn
}

output "turn_cluster_arn" {
  description = "ECS cluster the router launches one Fargate task per SME turn on."
  value       = aws_ecs_cluster.turns.arn
}

output "turn_task_family" {
  description = "Task definition family of the SME turn task; the router runs its latest active revision."
  value       = local.turn_name
}

output "sessions_bucket" {
  description = "Bucket that holds each org's SME sessions under orgs/<org_id>/sessions/."
  value       = aws_s3_bucket.sessions.id
}

output "lease_table" {
  description = "DynamoDB table of per-agent turn leases, keyed <org_id>#lease#<agent_id>."
  value       = aws_dynamodb_table.leases.name
}

output "tenant_key_arn" {
  description = "ARN of the pooled tenant KMS key that encrypts the sessions bucket."
  value       = aws_kms_key.tenant.arn
}
