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


run "the_router_reads_the_ingress_queue_once_deployed" {
  command = plan

  assert {
    condition     = aws_lambda_function.router.function_name == "omnissiah-router" && aws_lambda_function.router.handler == "omnissiah.cloud.router.entrypoint.handler"
    error_message = "The deploy workflow updates omnissiah-router and the handler path must match the package."
  }

  assert {
    condition     = aws_lambda_function.router.architectures == tolist(["arm64"]) && aws_lambda_function.router.runtime == "python3.13"
    error_message = "The deploy workflow builds for python3.13 on arm64."
  }

  assert {
    condition     = aws_lambda_function.router.timeout * 6 <= aws_sqs_queue.ingress.visibility_timeout_seconds && aws_lambda_function.router.timeout * 6 <= aws_sqs_queue.wakes.visibility_timeout_seconds && aws_lambda_function.router.timeout * 6 <= aws_sqs_queue.parked.visibility_timeout_seconds
    error_message = "Each queue the router reads must hide a message for at least six times the router's timeout."
  }

  assert {
    condition     = !aws_lambda_event_source_mapping.router_ingress.enabled && !aws_lambda_event_source_mapping.router_wakes.enabled && !aws_lambda_event_source_mapping.router_parked.enabled
    error_message = "The mappings start disabled, so the placeholder never burns a message's receives; the deploy workflow enables them."
  }

  assert {
    condition     = aws_lambda_event_source_mapping.router_ingress.function_response_types == toset(["ReportBatchItemFailures"]) && aws_lambda_event_source_mapping.router_wakes.function_response_types == toset(["ReportBatchItemFailures"]) && aws_lambda_event_source_mapping.router_parked.function_response_types == toset(["ReportBatchItemFailures"])
    error_message = "The router reports partial batch failures."
  }

  assert {
    condition     = aws_lambda_function.router.environment[0].variables["STANDUPLESS_PARAMETER"] == "/omnissiah/trackers/standupless" && aws_lambda_function.router.environment[0].variables["LINEAR_PARAMETER"] == "/omnissiah/trackers/linear"
    error_message = "The router reads issues with the tracker credentials."
  }

  assert {
    condition     = aws_lambda_function.router.environment[0].variables["AGENT_QUEUE_PREFIX"] == "omnissiah"
    error_message = "Agent queues must be named under the name prefix."
  }
}

run "queues_are_encrypted_retained_and_dead_lettered" {
  command = plan

  assert {
    condition     = aws_sqs_queue.agent_dead_letter.fifo_queue && aws_sqs_queue.parked.fifo_queue && !aws_sqs_queue.wakes.fifo_queue
    error_message = "The agent dead-letter and parked queues are FIFO; the wake queue is standard, so it can delay messages."
  }

  assert {
    condition     = alltrue([for q in [aws_sqs_queue.agent_dead_letter, aws_sqs_queue.parked, aws_sqs_queue.wakes, aws_sqs_queue.wake_dead_letter] : q.sqs_managed_sse_enabled && q.message_retention_seconds == 1209600])
    error_message = "Every router queue is encrypted at no cost and keeps messages for 14 days."
  }

  assert {
    condition     = length(aws_cloudwatch_metric_alarm.dead_letters) == 3
    error_message = "Each dead-letter queue has an alarm."
  }
}

run "the_config_bucket_is_private_and_versioned" {
  command = plan

  assert {
    condition     = aws_s3_bucket.config.bucket == "omnissiah-config-123456789012"
    error_message = "The config bucket is named for the prefix and account."
  }

  assert {
    condition     = aws_s3_bucket_public_access_block.config.block_public_acls && aws_s3_bucket_public_access_block.config.block_public_policy && aws_s3_bucket_public_access_block.config.ignore_public_acls && aws_s3_bucket_public_access_block.config.restrict_public_buckets
    error_message = "The config bucket blocks all public access."
  }

  assert {
    condition     = aws_s3_bucket_versioning.config.versioning_configuration[0].status == "Enabled" && aws_s3_bucket_ownership_controls.config.rule[0].object_ownership == "BucketOwnerEnforced"
    error_message = "The config bucket is versioned and owner-enforced."
  }
}

run "the_router_role_grants_only_what_the_handler_calls" {
  command = plan

  override_resource {
    target          = aws_s3_bucket.config
    override_during = plan
    values = {
      id  = "omnissiah-config-123456789012"
      arn = "arn:aws:s3:::omnissiah-config-123456789012"
    }
  }

  assert {
    condition = toset(flatten([
      for statement in data.aws_iam_policy_document.router.statement : statement.actions
      ])) == toset([
      "logs:CreateLogStream",
      "logs:PutLogEvents",
      "s3:GetObject",
      "s3:ListBucket",
      "sqs:ChangeMessageVisibility",
      "sqs:DeleteMessage",
      "sqs:GetQueueAttributes",
      "sqs:ReceiveMessage",
      "sqs:SendMessage",
      "sqs:CreateQueue",
      "sqs:GetQueueUrl",
      "sqs:TagQueue",
      "ecs:RunTask",
      "ecs:TagResource",
      "iam:PassRole",
      "dynamodb:GetItem",
      "dynamodb:PutItem",
      "dynamodb:Query",
    ])
    error_message = "The router role may only log, read routing tables, consume its queues, manage agent queues, gate and launch turn tasks, and sync the turn orgs' registries."
  }

  assert {
    condition     = toset(one([for statement in data.aws_iam_policy_document.router.statement : statement.actions if statement.sid == "RegistryGates"])) == toset(["dynamodb:GetItem"])
    error_message = "The router's gates only read the kill switch and SMEs; registry writes belong to the scoped RegistrySync statement."
  }

  assert {
    condition     = one([for statement in data.aws_iam_policy_document.router.statement : statement.resources if statement.sid == "MissingRoutingTables"]) == toset(["arn:aws:s3:::omnissiah-config-123456789012"])
    error_message = "The router lists only the config bucket, so a missing routing table reads as NoSuchKey rather than AccessDenied."
  }
}

run "the_router_knows_no_turn_orgs_until_a_task_exists" {
  command = plan

  assert {
    condition     = aws_lambda_function.router.environment[0].variables["TURN_ORG_IDS"] == ""
    error_message = "With no turn task definition the router answers every turn as not deployed."
  }

  assert {
    condition     = one([for statement in data.aws_iam_policy_document.router.statement : statement.resources if statement.sid == "AgentQueues"]) == toset(["arn:aws:sqs:us-west-2:123456789012:omnissiah-sme-*"])
    error_message = "The router may create and send to only the agent queues."
  }
}

run "the_router_syncs_each_turn_orgs_registry_on_a_schedule" {
  command = plan

  assert {
    condition     = length(aws_cloudwatch_event_rule.registry_sync) == 1 && aws_cloudwatch_event_rule.registry_sync[0].schedule_expression == "rate(15 minutes)"
    error_message = "Staging runs turns for its dogfood org, so its registry syncs every 15 minutes."
  }

  assert {
    condition     = jsondecode(aws_cloudwatch_event_target.registry_sync[0].input) == { omnissiah = "registry-sync" }
    error_message = "The schedule invokes the router with the event it recognises as the registry sync."
  }

  assert {
    condition     = aws_lambda_permission.registry_sync[0].principal == "events.amazonaws.com" && aws_lambda_permission.registry_sync[0].function_name == "omnissiah-router"
    error_message = "EventBridge must be allowed to invoke the router."
  }

  assert {
    condition     = aws_lambda_function.router.environment[0].variables["REGISTRY_SYNC_ORG_IDS"] == "webbpulse"
    error_message = "The router syncs exactly the turn orgs."
  }

  assert {
    condition     = local.registry_sync_partitions == ["registry#webbpulse"]
    error_message = "The router may write only the turn orgs' registry partitions."
  }
}

run "an_environment_without_turn_orgs_schedules_no_sync" {
  command = plan

  variables {
    environment = "production"
  }

  assert {
    condition     = length(aws_cloudwatch_event_rule.registry_sync) == 0 && length(aws_lambda_permission.registry_sync) == 0
    error_message = "With no turn org there is no registry to sync."
  }

  assert {
    condition     = local.registry_sync_partitions == []
    error_message = "With no turn org the router may write no registry partition."
  }
}
