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
  target          = aws_ssm_parameter.github_app_private_key
  override_during = plan
  values = {
    arn = "arn:aws:ssm:us-west-2:123456789012:parameter/omnissiah/github-app-private-key"
  }
}

override_resource {
  target          = aws_ssm_parameter.tracker_credentials["standupless"]
  override_during = plan
  values = {
    arn = "arn:aws:ssm:us-west-2:123456789012:parameter/omnissiah/trackers/standupless"
  }
}

override_resource {
  target          = aws_ssm_parameter.tracker_credentials["linear"]
  override_during = plan
  values = {
    arn = "arn:aws:ssm:us-west-2:123456789012:parameter/omnissiah/trackers/linear"
  }
}

override_resource {
  target          = aws_iam_role.turn_model
  override_during = plan
  values = {
    arn = "arn:aws:iam::123456789012:role/omnissiah-turn-model"
  }
}

override_resource {
  target          = aws_s3_bucket.config
  override_during = plan
  values = {
    id  = "omnissiah-config-123456789012"
    arn = "arn:aws:s3:::omnissiah-config-123456789012"
  }
}

override_resource {
  target          = aws_dynamodb_table.durable["registry"]
  override_during = plan
  values = {
    arn = "arn:aws:dynamodb:us-west-2:123456789012:table/omnissiah-registry"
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
      "CONFIG_BUCKET", "REGISTRY_TABLE", "OMNISSIAH_MODEL_INVOCATION_ENABLED", "MODEL_ROLE_ARN",
    ])
    error_message = "The entrypoint reads exactly these settings from its environment."
  }

  assert {
    condition     = aws_lambda_function.router.environment[0].variables["TURN_ORG_IDS"] == "org-a,org-b,webbpulse"
    error_message = "Once the task exists the router launches turns for every turn org."
  }
}

run "staging_seeds_the_task_from_the_newest_published_image" {
  command = plan

  override_data {
    target = data.aws_ecr_images.turn_runtime[0]
    values = {
      image_ids = [{ image_digest = "sha256:1111111111111111111111111111111111111111111111111111111111111111", image_tag = "abc" }]
    }
  }

  override_data {
    target = data.aws_ecr_image.turn_runtime[0]
    values = {
      image_digest = "sha256:2222222222222222222222222222222222222222222222222222222222222222"
    }
  }

  assert {
    condition     = jsondecode(aws_ecs_task_definition.turn[0].container_definitions)[0].image == "123456789012.dkr.ecr.us-west-2.amazonaws.com/omnissiah-turn-runtime@sha256:2222222222222222222222222222222222222222222222222222222222222222"
    error_message = "With no pinned digest, staging runs the most recently pushed image."
  }

  assert {
    condition     = data.aws_ecr_image.turn_runtime[0].most_recent && data.aws_ecr_image.turn_runtime[0].repository_name == "omnissiah-turn-runtime"
    error_message = "The seed image is the newest one in the turn-runtime repository."
  }
}

run "a_pinned_digest_skips_the_registry_lookup" {
  command = plan

  variables {
    turn_image_digest = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
  }

  assert {
    condition     = length(data.aws_ecr_images.turn_runtime) == 0 && length(data.aws_ecr_image.turn_runtime) == 0
    error_message = "A pinned digest is used as is, without reading the repository."
  }
}

run "production_waits_for_a_pinned_digest" {
  command = plan

  variables {
    environment = "production"
  }

  assert {
    condition     = length(data.aws_ecr_images.turn_runtime) == 0 && length(aws_ecs_task_definition.turn) == 0
    error_message = "Production does not read a repository its first apply creates, so it registers no task until a digest is pinned."
  }

  assert {
    condition     = !contains(keys(aws_iam_role.turn_org), "webbpulse")
    error_message = "The staging dogfood org gets no production role."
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
    condition     = one(one(aws_s3_bucket_server_side_encryption_configuration.sessions.rule).apply_server_side_encryption_by_default).sse_algorithm == "AES256"
    error_message = "Sessions are encrypted with free SSE-S3, not a paid customer-managed KMS key."
  }

  assert {
    condition     = one(one(aws_s3_bucket_lifecycle_configuration.sessions.rule).noncurrent_version_expiration).noncurrent_days == 30 && one(one(aws_s3_bucket_lifecycle_configuration.sessions.rule).abort_incomplete_multipart_upload).days_after_initiation == 1
    error_message = "Old session versions expire after 30 days and abandoned uploads after a day."
  }

  assert {
    condition     = aws_s3_bucket_policy.sessions.bucket == "omnissiah-sessions-123456789012"
    error_message = "The sessions bucket carries the TLS-only policy."
  }

  assert {
    condition = anytrue([
      for statement in data.aws_iam_policy_document.sessions_tls_only.statement :
      statement.effect == "Deny" && contains(statement.actions, "s3:*") && anytrue([
        for condition in statement.condition :
        condition.test == "Bool" && condition.variable == "aws:SecureTransport" && contains(condition.values, "false")
      ])
    ])
    error_message = "Every request to the sessions bucket over plain HTTP is denied."
  }
}

run "each_org_gets_a_role_scoped_by_its_tag" {
  command = plan

  assert {
    condition     = length(aws_iam_role.turn_org) == 3 && aws_iam_role.turn_org["org-a"].tags["omnissiah:org_id"] == "org-a"
    error_message = "Every org gets its own task role carrying its org_id tag."
  }

  assert {
    condition     = contains(keys(aws_iam_role.turn_org), "webbpulse")
    error_message = "Staging always runs turns for its dogfood org."
  }

  assert {
    condition     = one([for statement in data.aws_iam_policy_document.turn_org.statement : statement.resources if statement.sid == "OrgManifest"]) == toset(["arn:aws:s3:::omnissiah-config-123456789012/orgs/$${aws:PrincipalTag/omnissiah:org_id}/manifest.yaml"])
    error_message = "A turn reads only its own org's manifest from the config bucket."
  }

  assert {
    condition     = toset(one([for statement in data.aws_iam_policy_document.turn_org.statement : one(statement.condition).values if statement.sid == "OrgRegistry"])) == toset(["registry#$${aws:PrincipalTag/omnissiah:org_id}"])
    error_message = "A turn reaches only its own org's partition of the registry table."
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
    condition = !anytrue([
      for statement in data.aws_iam_policy_document.turn_org.statement :
      contains(statement.actions, "ssm:GetParameter") && contains(statement.resources, "arn:aws:ssm:us-west-2:123456789012:parameter/omnissiah/github-app-private-key")
    ])
    error_message = "A turn never reads the GitHub App private key parameter."
  }

  assert {
    condition     = alltrue(flatten([for statement in data.aws_iam_policy_document.turn_org.statement : [for action in statement.actions : !startswith(action, "ssm:")]]))
    error_message = "A turn reads no SSM parameter: the entrypoint opens only S3, DynamoDB and SQS clients."
  }

  assert {
    condition     = alltrue(flatten([for statement in data.aws_iam_policy_document.turn_org.statement : [for action in statement.actions : !startswith(action, "kms:")]]))
    error_message = "Turn roles need no KMS grant: sessions use SSE-S3, not a customer-managed key."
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
    condition     = one([for statement in data.aws_iam_policy_document.turn_model.statement : statement.resources if statement.sid == "BedrockProfiles"]) == toset(["arn:aws:bedrock:us-west-2:123456789012:inference-profile/us.anthropic.claude-opus-5-5", "arn:aws:bedrock:us-west-2:123456789012:inference-profile/us.anthropic.claude-fable-5-2"])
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

run "turn_task_egress_is_https_only" {
  command = plan

  override_resource {
    target          = aws_security_group.turns
    override_during = plan
    values = {
      id = "sg-0123456789abcdef0"
    }
  }

  assert {
    condition     = aws_vpc_security_group_egress_rule.turns_https.ip_protocol == "tcp" && aws_vpc_security_group_egress_rule.turns_https.from_port == 443 && aws_vpc_security_group_egress_rule.turns_https.to_port == 443
    error_message = "The turn security group's one egress rule allows TCP to port 443 and nothing else."
  }

  assert {
    condition     = aws_vpc_security_group_egress_rule.turns_https.cidr_ipv4 == "0.0.0.0/0" && aws_vpc_security_group_egress_rule.turns_https.cidr_ipv6 == null && aws_vpc_security_group_egress_rule.turns_https.prefix_list_id == null && aws_vpc_security_group_egress_rule.turns_https.referenced_security_group_id == null
    error_message = "HTTPS egress stays open to IPv4 for Bedrock, SQS, ECR, Logs, GitHub and the trackers, which have no free endpoints; a check's own network is blocked in the image."
  }

  assert {
    condition     = aws_vpc_security_group_egress_rule.turns_https.security_group_id == aws_security_group.turns.id && aws_lambda_function.router.environment[0].variables["TURN_SECURITY_GROUP"] == aws_security_group.turns.id
    error_message = "The router launches turns in the security group that carries the HTTPS-only rule."
  }
}

run "the_cli_signs_with_a_bedrock_only_role_and_no_turn_role_reads_secrets" {
  command = plan

  variables {
    turn_image_digest = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
  }

  assert {
    condition     = alltrue(flatten([for statement in data.aws_iam_policy_document.turn_org.statement : [for action in statement.actions : !startswith(action, "bedrock:")]]))
    error_message = "The task role holds no Bedrock action: only the model role, which the CLI signs with, invokes models."
  }

  assert {
    condition     = one([for statement in data.aws_iam_policy_document.turn_org.statement : statement.actions if statement.sid == "ModelRole"]) == toset(["sts:AssumeRole"]) && length([for statement in data.aws_iam_policy_document.turn_org.statement : statement if anytrue([for action in statement.actions : startswith(action, "sts:")])]) == 1
    error_message = "The task role's only STS grant is assuming the model role."
  }

  assert {
    condition     = toset(flatten([for statement in data.aws_iam_policy_document.turn_model.statement : statement.actions])) == toset(["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"])
    error_message = "The model role can invoke the configured models and nothing else, so the CLI and anything it runs cannot read a parameter, session, registry or queue."
  }

  assert {
    condition     = toset(one([for statement in data.aws_iam_policy_document.turn_model_assume.statement : one(statement.condition).values])) == toset(["arn:aws:iam::123456789012:role/omnissiah-turn-org-*"]) && one([for statement in data.aws_iam_policy_document.turn_model_assume.statement : one(statement.condition).variable]) == "aws:PrincipalArn"
    error_message = "Only the per-org turn roles may assume the model role."
  }

  assert {
    condition     = aws_iam_role.turn_model.max_session_duration == 3600
    error_message = "A model role session lasts at most an hour, the role-chaining limit; the task refreshes it."
  }

  assert {
    condition = alltrue(flatten([
      for document in [data.aws_iam_policy_document.turn_org, data.aws_iam_policy_document.turn_model, data.aws_iam_policy_document.turn_execution] : [
        for statement in document.statement : [
          for action in statement.actions : !can(regex("^(ssm|secretsmanager|kms):", lower(action)))
        ]
      ]
    ]))
    error_message = "No role a turn task runs with, or pulls its image with, reads SSM parameters or Secrets Manager secrets, or decrypts with KMS."
  }

  assert {
    condition     = alltrue([for container in jsondecode(aws_ecs_task_definition.turn[0].container_definitions) : !contains(keys(container), "secrets")])
    error_message = "The turn container is injected no secret: the execution role resolves no parameter or secret into it."
  }

  assert {
    condition     = jsondecode(aws_ecs_task_definition.turn[0].container_definitions)[0].environment[index([for env in jsondecode(aws_ecs_task_definition.turn[0].container_definitions)[0].environment : env.name], "MODEL_ROLE_ARN")].value == aws_iam_role.turn_model.arn
    error_message = "The task learns the model role from its environment."
  }
}
