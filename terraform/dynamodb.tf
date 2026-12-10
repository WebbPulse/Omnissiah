locals {
  pitr_tables = {
    registry = "${var.name_prefix}-registry"
    audit    = "${var.name_prefix}-audit"
  }

  ttl_tables = {
    locks  = "${var.name_prefix}-locks"
    budget = "${var.name_prefix}-budget"
  }
}

resource "aws_dynamodb_table" "durable" {
  for_each = local.pitr_tables

  name                        = each.value
  billing_mode                = "PAY_PER_REQUEST"
  hash_key                    = "pk"
  range_key                   = "sk"
  deletion_protection_enabled = var.environment == "production"

  attribute {
    name = "pk"
    type = "S"
  }

  attribute {
    name = "sk"
    type = "S"
  }

  point_in_time_recovery {
    enabled = true
  }
}

resource "aws_dynamodb_table" "expiring" {
  #checkov:skip=CKV_AWS_28:Lock and budget items expire by TTL and are rebuilt by their owners; only the registry and audit tables need point-in-time recovery.
  for_each = local.ttl_tables

  name                        = each.value
  billing_mode                = "PAY_PER_REQUEST"
  hash_key                    = "pk"
  range_key                   = "sk"
  deletion_protection_enabled = var.environment == "production"

  attribute {
    name = "pk"
    type = "S"
  }

  attribute {
    name = "sk"
    type = "S"
  }

  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }
}

output "registry_table_name" {
  description = "Name of the DynamoDB table holding the SME registry, with point-in-time recovery."
  value       = aws_dynamodb_table.durable["registry"].name
}

output "registry_table_arn" {
  description = "ARN of the DynamoDB registry table, for task roles that read or write the registry."
  value       = aws_dynamodb_table.durable["registry"].arn
}

output "audit_table_name" {
  description = "Name of the DynamoDB table holding the audit trail, with point-in-time recovery."
  value       = aws_dynamodb_table.durable["audit"].name
}

output "audit_table_arn" {
  description = "ARN of the DynamoDB audit table, for task roles that append audit events."
  value       = aws_dynamodb_table.durable["audit"].arn
}

output "lock_table_name" {
  description = "Name of the DynamoDB table DynamoLockQueue keeps wakes, leases and the fence counter in. Idle agent items expire on expires_at."
  value       = aws_dynamodb_table.expiring["locks"].name
}

output "lock_table_arn" {
  description = "ARN of the DynamoDB locks table, for task roles that claim, renew and end leases. They need GetItem, PutItem, Query and UpdateItem."
  value       = aws_dynamodb_table.expiring["locks"].arn
}

output "budget_table_name" {
  description = "Name of the DynamoDB table holding daily budget reservations and alarms. Items expire on expires_at."
  value       = aws_dynamodb_table.expiring["budget"].name
}

output "budget_table_arn" {
  description = "ARN of the DynamoDB budget table, for task roles that reserve and settle spend."
  value       = aws_dynamodb_table.expiring["budget"].arn
}

output "dedup_table_name" {
  description = "Name of the DynamoDB dedup table: the webhook replay table, keyed by pk with TTL on expires_at. Event dedup claims share it under their own pk prefix."
  value       = aws_dynamodb_table.ingress_replay.name
}

output "dedup_table_arn" {
  description = "ARN of the DynamoDB dedup table, shared with the webhook replay guard."
  value       = aws_dynamodb_table.ingress_replay.arn
}
