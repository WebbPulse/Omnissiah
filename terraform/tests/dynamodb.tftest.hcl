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

run "every_table_is_on_demand_with_a_pk_and_sk" {
  command = plan

  assert {
    condition = alltrue([
      for table in concat(values(aws_dynamodb_table.durable), values(aws_dynamodb_table.expiring)) :
      table.billing_mode == "PAY_PER_REQUEST" && table.hash_key == "pk" && table.range_key == "sk"
    ])
    error_message = "Every table must bill per request, so it costs nothing at rest, and key on pk and sk."
  }

  assert {
    condition = alltrue([
      for table in concat(values(aws_dynamodb_table.durable), values(aws_dynamodb_table.expiring)) :
      length(table.server_side_encryption) == 0
    ])
    error_message = "Every table must use the free AWS-owned key, not a paid customer-managed KMS key."
  }

  assert {
    condition = (
      aws_dynamodb_table.durable["registry"].name == "omnissiah-registry" &&
      aws_dynamodb_table.durable["audit"].name == "omnissiah-audit" &&
      aws_dynamodb_table.expiring["locks"].name == "omnissiah-locks" &&
      aws_dynamodb_table.expiring["budget"].name == "omnissiah-budget"
    )
    error_message = "Table names must start with name_prefix."
  }
}

run "the_registry_and_audit_tables_have_point_in_time_recovery" {
  command = plan

  assert {
    condition = alltrue([
      for table in values(aws_dynamodb_table.durable) : table.point_in_time_recovery[0].enabled
    ])
    error_message = "The registry and audit tables must keep point-in-time recovery on."
  }

  assert {
    condition     = toset(keys(aws_dynamodb_table.durable)) == toset(["registry", "audit"])
    error_message = "Point-in-time recovery is for the registry and audit tables."
  }
}

run "lock_and_budget_items_expire_on_expires_at" {
  command = plan

  assert {
    condition = alltrue([
      for table in values(aws_dynamodb_table.expiring) :
      table.ttl[0].enabled && table.ttl[0].attribute_name == "expires_at"
    ])
    error_message = "The locks and budget tables must expire items on expires_at, which DynamoLockQueue sets on idle agents."
  }

  assert {
    condition     = aws_dynamodb_table.ingress_replay.ttl[0].enabled
    error_message = "The replay table doubles as the dedup table and must expire its claims."
  }
}

run "tables_are_deletion_protected_only_in_production" {
  command = plan

  assert {
    condition = alltrue([
      for table in concat(values(aws_dynamodb_table.durable), values(aws_dynamodb_table.expiring)) :
      !table.deletion_protection_enabled
    ])
    error_message = "Staging tables must stay deletable."
  }
}

run "production_tables_are_deletion_protected" {
  command = plan

  variables {
    environment = "production"
  }

  assert {
    condition = alltrue([
      for table in concat(values(aws_dynamodb_table.durable), values(aws_dynamodb_table.expiring)) :
      table.deletion_protection_enabled
    ])
    error_message = "Production tables must be deletion protected."
  }
}

run "table_names_and_arns_are_exposed_for_the_turn_task" {
  command = plan

  assert {
    condition = (
      output.lock_table_name == "omnissiah-locks" &&
      output.registry_table_name == "omnissiah-registry" &&
      output.audit_table_name == "omnissiah-audit" &&
      output.budget_table_name == "omnissiah-budget" &&
      output.dedup_table_name == "omnissiah-webhook-replay"
    )
    error_message = "The turn task reads every table name from the outputs."
  }
}
