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

  mock_data "aws_vpc" {
    defaults = {
      id = "vpc-0123456789abcdef0"
    }
  }

  mock_data "aws_subnets" {
    defaults = {
      ids = ["subnet-0aaaaaaaaaaaaaaaa", "subnet-0bbbbbbbbbbbbbbbb"]
    }
  }

  mock_resource "aws_iam_openid_connect_provider" {
    defaults = {
      arn = "arn:aws:iam::123456789012:oidc-provider/token.actions.githubusercontent.com"
    }
  }

  mock_resource "aws_ecs_cluster" {
    defaults = {
      arn = "arn:aws:ecs:us-west-2:123456789012:cluster/omnissiah-turn"
    }
  }

  mock_resource "aws_kms_key" {
    defaults = {
      arn = "arn:aws:kms:us-west-2:123456789012:key/00000000-0000-0000-0000-000000000000"
    }
  }

  mock_resource "aws_iam_role" {
    defaults = {
      arn = "arn:aws:iam::123456789012:role/omnissiah-turn-execution"
    }
  }
}

override_resource {
  target          = aws_s3_bucket.sessions
  override_during = plan
  values = {
    id  = "omnissiah-sessions-123456789012"
    arn = "arn:aws:s3:::omnissiah-sessions-123456789012"
  }
}

override_resource {
  target          = aws_ecr_repository.turn_runtime
  override_during = plan
  values = {
    arn            = "arn:aws:ecr:us-west-2:123456789012:repository/omnissiah-turn-runtime"
    repository_url = "123456789012.dkr.ecr.us-west-2.amazonaws.com/omnissiah-turn-runtime"
  }
}


override_resource {
  target          = aws_secretsmanager_secret.github_app_private_key
  override_during = plan
  values = {
    arn = "arn:aws:secretsmanager:us-west-2:123456789012:secret:omnissiah/github-app-private-key-AbCdEf"
  }
}

override_resource {
  target          = aws_secretsmanager_secret.tracker_credentials["standupless"]
  override_during = plan
  values = {
    arn = "arn:aws:secretsmanager:us-west-2:123456789012:secret:omnissiah/trackers/standupless-AbCdEf"
  }
}

override_resource {
  target          = aws_secretsmanager_secret.tracker_credentials["linear"]
  override_during = plan
  values = {
    arn = "arn:aws:secretsmanager:us-west-2:123456789012:secret:omnissiah/trackers/linear-AbCdEf"
  }
}

override_resource {
  target          = aws_cloudwatch_log_group.turns
  override_during = plan
  values = {
    name = "/ecs/omnissiah-turn"
  }
}

variables {
  environment  = "staging"
  turn_org_ids = ["org-a", "org-b"]
}

run "no_task_definition_until_an_image_is_published" {
  command = plan

  assert {
    condition     = length(aws_ecs_task_definition.turn) == 0
    error_message = "Without an image there is nothing to run, so no task definition is registered."
  }

  assert {
    condition     = aws_ecs_cluster.turns.name == "omnissiah-turn" && one(aws_ecs_cluster.turns.setting).value == "disabled"
    error_message = "The cluster is named for the router's launcher and pays for no Container Insights."
  }
}

run "the_turn_task_runs_on_fargate_with_sized_storage" {
  command = plan

  variables {
    turn_image_digest = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
  }

  assert {
    condition     = aws_ecs_task_definition.turn[0].requires_compatibilities == toset(["FARGATE"]) && aws_ecs_task_definition.turn[0].network_mode == "awsvpc"
    error_message = "Turns run on Fargate, never EC2."
  }

  assert {
    condition     = one(aws_ecs_task_definition.turn[0].ephemeral_storage).size_in_gib == 100 && one(aws_ecs_task_definition.turn[0].runtime_platform).cpu_architecture == "ARM64"
    error_message = "The task gets 100 GiB of ephemeral storage by default and runs on arm64."
  }

  assert {
    condition     = jsondecode(aws_ecs_task_definition.turn[0].container_definitions)[0].image == "123456789012.dkr.ecr.us-west-2.amazonaws.com/omnissiah-turn-runtime@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    error_message = "The task runs the commit-tagged image from the turn-runtime repository."
  }

  assert {
    condition = toset([for env in jsondecode(aws_ecs_task_definition.turn[0].container_definitions)[0].environment : env.name]) == toset([
      "SESSIONS_BUCKET", "LEASE_TABLE", "AGENT_QUEUE_PREFIX", "BEDROCK_OPUS_MODEL", "BEDROCK_FABLE_MODEL",
    ])
    error_message = "The entrypoint reads exactly these settings from its environment."
  }
}

run "an_image_must_be_pinned_by_digest" {
  command = plan

  variables {
    turn_image_digest = "latest"
  }

  expect_failures = [var.turn_image_digest]
}

run "the_sessions_bucket_follows_the_sessions_decision" {
  command = plan

  assert {
    condition     = one(aws_s3_bucket_versioning.sessions.versioning_configuration).status == "Enabled"
    error_message = "Sessions are versioned."
  }

  assert {
    condition     = one(aws_s3_bucket_ownership_controls.sessions.rule).object_ownership == "BucketOwnerEnforced"
    error_message = "ACLs are disabled on the sessions bucket."
  }

  assert {
    condition     = aws_s3_bucket_public_access_block.sessions.block_public_acls && aws_s3_bucket_public_access_block.sessions.block_public_policy && aws_s3_bucket_public_access_block.sessions.ignore_public_acls && aws_s3_bucket_public_access_block.sessions.restrict_public_buckets
    error_message = "All public access to sessions is blocked."
  }

  assert {
    condition     = one(aws_s3_bucket_server_side_encryption_configuration.sessions.rule).bucket_key_enabled && one(one(aws_s3_bucket_server_side_encryption_configuration.sessions.rule).apply_server_side_encryption_by_default).sse_algorithm == "aws:kms"
    error_message = "Sessions are encrypted with the tenant CMK behind an S3 bucket key."
  }

  assert {
    condition     = one(one(aws_s3_bucket_lifecycle_configuration.sessions.rule).noncurrent_version_expiration).noncurrent_days == 30 && one(one(aws_s3_bucket_lifecycle_configuration.sessions.rule).abort_incomplete_multipart_upload).days_after_initiation == 1
    error_message = "Old session versions expire after 30 days and abandoned uploads after a day."
  }

  assert {
    condition     = aws_kms_alias.tenant.name == "alias/omnissiah-staging/tenant" && aws_kms_key.tenant.enable_key_rotation
    error_message = "The pooled tenant key is named per environment and rotates."
  }
}

run "each_org_gets_a_role_scoped_by_its_tag" {
  command = plan

  assert {
    condition     = length(aws_iam_role.turn_org) == 2 && aws_iam_role.turn_org["org-a"].tags["omnissiah:org_id"] == "org-a"
    error_message = "Every org gets its own task role carrying its org_id tag."
  }

  assert {
    condition     = aws_iam_role.turn_org["org-a"].name == "omnissiah-turn-org-${substr(sha256("org-a"), 0, 20)}" && length(aws_iam_role.turn_org["org-a"].name) <= 64
    error_message = "Org role names are the prefix the launcher derives plus a digest of the org id."
  }

  assert {
    condition     = one([for statement in data.aws_iam_policy_document.turn_org.statement : statement.resources if statement.sid == "SessionObjects"]) == toset(["arn:aws:s3:::omnissiah-sessions-123456789012/orgs/$${aws:PrincipalTag/omnissiah:org_id}/sessions/*"])
    error_message = "A turn reaches only its own org's session objects."
  }

  assert {
    condition     = one([for statement in data.aws_iam_policy_document.turn_org.statement : statement.resources if statement.sid == "AgentSecrets"]) == toset(["arn:aws:secretsmanager:us-west-2:123456789012:secret:omnissiah/github-app-private-key-AbCdEf", "arn:aws:secretsmanager:us-west-2:123456789012:secret:omnissiah/trackers/standupless-AbCdEf", "arn:aws:secretsmanager:us-west-2:123456789012:secret:omnissiah/trackers/linear-AbCdEf"])
    error_message = "A turn reads the GitHub App key and each tracker credential, and no other secret."
  }

  assert {
    condition     = toset(one([for statement in data.aws_iam_policy_document.turn_org.statement : one(statement.condition).values if statement.sid == "AgentLease"])) == toset(["queue#$${aws:PrincipalTag/omnissiah:org_id}"])
    error_message = "A turn reaches only its own org's partition of the locks table."
  }

  assert {
    condition     = one([for statement in data.aws_iam_policy_document.turn_org.statement : one(statement.condition).variable if statement.sid == "AgentQueue"]) == "aws:ResourceTag/omnissiah:org_id"
    error_message = "A turn reaches only queues tagged with its own org."
  }

  assert {
    condition     = one([for statement in data.aws_iam_policy_document.turn_org.statement : statement.resources if statement.sid == "BedrockProfiles"]) == toset(["arn:aws:bedrock:us-west-2:123456789012:inference-profile/us.anthropic.claude-opus-5-5", "arn:aws:bedrock:us-west-2:123456789012:inference-profile/us.anthropic.claude-fable-5-2"])
    error_message = "A turn invokes only the configured Opus and Fable inference profiles."
  }

  assert {
    condition = alltrue(flatten([
      for statement in data.aws_iam_policy_document.turn_org.statement : [
        for action in statement.actions : !endswith(action, ":*") && action != "*"
      ]
    ]))
    error_message = "The turn role names each action it needs."
  }
}

run "the_router_may_only_launch_turn_tasks" {
  command = plan

  assert {
    condition     = one([for statement in data.aws_iam_policy_document.router.statement : statement.resources if statement.sid == "LaunchTurns"]) == toset(["arn:aws:ecs:us-west-2:123456789012:task-definition/omnissiah-turn:*"])
    error_message = "The router runs only the turn task family."
  }

  assert {
    condition     = toset(one([for statement in data.aws_iam_policy_document.router.statement : one(statement.condition).values if statement.sid == "PassTurnRoles"])) == toset(["ecs-tasks.amazonaws.com"])
    error_message = "The router passes turn roles only to ECS tasks."
  }

  assert {
    condition     = contains(one([for statement in data.aws_iam_policy_document.router.statement : statement.resources if statement.sid == "PassTurnRoles"]), "arn:aws:iam::123456789012:role/omnissiah-turn-org-*")
    error_message = "The router may pass only turn roles."
  }

  assert {
    condition     = aws_lambda_function.router.environment[0].variables["TURN_SUBNETS"] == "subnet-0aaaaaaaaaaaaaaaa,subnet-0bbbbbbbbbbbbbbbb" && aws_lambda_function.router.environment[0].variables["TURN_TASK_FAMILY"] == "omnissiah-turn"
    error_message = "The router learns where to launch turns from its environment."
  }

  assert {
    condition     = length(aws_vpc_security_group_egress_rule.turns_https.from_port == 443 ? [1] : []) == 1 && aws_vpc_security_group_egress_rule.turns_https.to_port == 443
    error_message = "Turn tasks may only make HTTPS connections out."
  }
}
