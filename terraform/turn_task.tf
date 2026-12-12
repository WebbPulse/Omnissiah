locals {
  turn_name            = "${var.name_prefix}-turn"
  turn_container       = "turn"
  turn_role_prefix     = "${var.name_prefix}-turn-org-"
  turn_role_arn_prefix = "arn:${local.partition}:iam::${local.account_id}:role/${local.turn_role_prefix}"
  turn_model_role      = "${local.turn_name}-model"
  turn_task_family_arn = "arn:${local.partition}:ecs:${var.aws_region}:${local.account_id}:task-definition/${local.turn_name}:*"
  turn_org_tag         = "omnissiah:org_id"

  environment_turn_org_ids = {
    staging    = ["webbpulse"]
    production = []
  }
  environment_reads_published_image = {
    staging    = true
    production = false
  }
  turn_org_ids = setunion(var.turn_org_ids, local.environment_turn_org_ids[var.environment])

  turn_org_roles = {
    for org_id in local.turn_org_ids : org_id => "${local.turn_role_prefix}${substr(sha256(org_id), 0, 20)}"
  }

  turn_published_digest = one(data.aws_ecr_image.turn_runtime[*].image_digest)
  turn_image_digest     = var.turn_image_digest != null ? var.turn_image_digest : local.turn_published_digest

  turn_bedrock_models = [for model in values(var.bedrock_models) : trimprefix(trimprefix(model, "us."), "global.")]
}

data "aws_ecr_images" "turn_runtime" {
  count = var.turn_image_digest == null && local.environment_reads_published_image[var.environment] ? 1 : 0

  repository_name = "${var.name_prefix}-turn-runtime"
}

data "aws_ecr_image" "turn_runtime" {
  count = length(flatten(data.aws_ecr_images.turn_runtime[*].image_ids)) > 0 ? 1 : 0

  repository_name = "${var.name_prefix}-turn-runtime"
  most_recent     = true
}

data "aws_vpc" "default" {
  default = true
}

data "aws_subnets" "default" {
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.default.id]
  }

  filter {
    name   = "default-for-az"
    values = ["true"]
  }
}

resource "aws_s3_bucket" "sessions" {
  bucket = "${var.name_prefix}-sessions-${local.account_id}"
}

resource "aws_s3_bucket_ownership_controls" "sessions" {
  bucket = aws_s3_bucket.sessions.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_public_access_block" "sessions" {
  bucket                  = aws_s3_bucket.sessions.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

data "aws_iam_policy_document" "sessions_tls_only" {
  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.sessions.arn, "${aws_s3_bucket.sessions.arn}/*"]

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "sessions" {
  bucket = aws_s3_bucket.sessions.id
  policy = data.aws_iam_policy_document.sessions_tls_only.json

  depends_on = [aws_s3_bucket_public_access_block.sessions]
}

resource "aws_s3_bucket_server_side_encryption_configuration" "sessions" {
  bucket = aws_s3_bucket.sessions.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_versioning" "sessions" {
  bucket = aws_s3_bucket.sessions.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "sessions" {
  bucket = aws_s3_bucket.sessions.id

  rule {
    id     = "expire-old-versions"
    status = "Enabled"

    filter {}

    noncurrent_version_expiration {
      noncurrent_days = 30
    }

    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }

  depends_on = [aws_s3_bucket_versioning.sessions]
}

resource "aws_ecs_cluster" "turns" {
  name = local.turn_name

  setting {
    name  = "containerInsights"
    value = "disabled"
  }
}

resource "aws_cloudwatch_log_group" "turns" {
  name              = "/ecs/${local.turn_name}"
  retention_in_days = var.turn_log_retention_days
}

resource "aws_security_group" "turns" {
  name        = local.turn_name
  description = "SME turn tasks: no inbound, HTTPS out only."
  vpc_id      = data.aws_vpc.default.id
}

resource "aws_vpc_security_group_egress_rule" "turns_https" {
  security_group_id = aws_security_group.turns.id
  description       = "HTTPS to Bedrock, S3, SQS, DynamoDB, ECR and the trackers."
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
}

data "aws_iam_policy_document" "turn_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

resource "aws_iam_role" "turn_execution" {
  name               = "${local.turn_name}-execution"
  description        = "Pulls the ${var.name_prefix} turn image and ships its logs in ${var.environment}."
  assume_role_policy = data.aws_iam_policy_document.turn_assume.json
}

data "aws_iam_policy_document" "turn_execution" {
  statement {
    sid       = "EcrAuthorizationToken"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }

  statement {
    sid       = "EcrPull"
    actions   = ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
    resources = [aws_ecr_repository.turn_runtime.arn]
  }

  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.turns.arn}:*"]
  }
}

resource "aws_iam_role_policy" "turn_execution" {
  name   = "execution"
  role   = aws_iam_role.turn_execution.id
  policy = data.aws_iam_policy_document.turn_execution.json
}

resource "aws_iam_role" "turn_unscoped" {
  name               = "${local.turn_name}-unscoped"
  description        = "Default task role of the ${var.name_prefix} turn task; it grants nothing, so a launch must name its org's role."
  assume_role_policy = data.aws_iam_policy_document.turn_assume.json
}

data "aws_iam_policy_document" "turn_org" {
  statement {
    sid       = "SessionObjects"
    actions   = ["s3:DeleteObject", "s3:GetObject", "s3:PutObject"]
    resources = ["${aws_s3_bucket.sessions.arn}/orgs/$${aws:PrincipalTag/${local.turn_org_tag}}/sessions/*"]
  }

  statement {
    sid       = "SessionListing"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.sessions.arn]

    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["orgs/$${aws:PrincipalTag/${local.turn_org_tag}}/sessions/*"]
    }
  }

  statement {
    sid       = "OrgManifest"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.config.arn}/orgs/$${aws:PrincipalTag/${local.turn_org_tag}}/manifest.yaml"]
  }

  statement {
    sid       = "OrgRegistry"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query"]
    resources = [aws_dynamodb_table.durable["registry"].arn]

    condition {
      test     = "ForAllValues:StringEquals"
      variable = "dynamodb:LeadingKeys"
      values   = ["registry#$${aws:PrincipalTag/${local.turn_org_tag}}"]
    }
  }

  statement {
    sid       = "AgentLease"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.expiring["locks"].arn]

    condition {
      test     = "ForAllValues:StringEquals"
      variable = "dynamodb:LeadingKeys"
      values   = ["queue#$${aws:PrincipalTag/${local.turn_org_tag}}"]
    }
  }

  statement {
    sid = "AgentQueue"
    actions = [
      "sqs:ChangeMessageVisibility",
      "sqs:DeleteMessage",
      "sqs:GetQueueAttributes",
      "sqs:GetQueueUrl",
      "sqs:ReceiveMessage",
    ]
    resources = [local.agent_queue_arn]

    condition {
      test     = "StringEquals"
      variable = "aws:ResourceTag/${local.turn_org_tag}"
      values   = ["$${aws:PrincipalTag/${local.turn_org_tag}}"]
    }
  }

  statement {
    sid       = "ModelRole"
    actions   = ["sts:AssumeRole"]
    resources = [aws_iam_role.turn_model.arn]
  }

  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.turns.arn}:*"]
  }
}

data "aws_iam_policy_document" "turn_model_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "AWS"
      identifiers = ["arn:${local.partition}:iam::${local.account_id}:root"]
    }

    condition {
      test     = "ArnLike"
      variable = "aws:PrincipalArn"
      values   = ["${local.turn_role_arn_prefix}*"]
    }
  }
}

resource "aws_iam_role" "turn_model" {
  name                 = local.turn_model_role
  description          = "Signs the ${var.name_prefix} Agent SDK CLI's Bedrock calls in ${var.environment}; only the per-org turn roles may assume it, and it can do nothing but invoke the configured models."
  assume_role_policy   = data.aws_iam_policy_document.turn_model_assume.json
  max_session_duration = 3600
}

data "aws_iam_policy_document" "turn_model" {
  statement {
    sid       = "BedrockProfiles"
    actions   = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
    resources = [for model in values(var.bedrock_models) : "arn:${local.partition}:bedrock:${var.aws_region}:${local.account_id}:inference-profile/${model}"]
  }

  statement {
    sid       = "BedrockModels"
    actions   = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
    resources = [for model in local.turn_bedrock_models : "arn:${local.partition}:bedrock:*::foundation-model/${model}"]

    condition {
      test     = "StringLike"
      variable = "bedrock:InferenceProfileArn"
      values   = ["arn:${local.partition}:bedrock:${var.aws_region}:${local.account_id}:inference-profile/*"]
    }
  }
}

resource "aws_iam_role_policy" "turn_model" {
  name   = "bedrock"
  role   = aws_iam_role.turn_model.id
  policy = data.aws_iam_policy_document.turn_model.json
}

resource "aws_iam_role" "turn_org" {
  for_each = local.turn_org_roles

  name               = each.value
  description        = "Runs ${var.name_prefix} SME turns for one org in ${var.environment}; scoped to that org by its ${local.turn_org_tag} tag."
  assume_role_policy = data.aws_iam_policy_document.turn_assume.json

  tags = {
    (local.turn_org_tag) = each.key
  }
}

resource "aws_iam_role_policy" "turn_org" {
  for_each = local.turn_org_roles

  name   = "turn"
  role   = aws_iam_role.turn_org[each.key].id
  policy = data.aws_iam_policy_document.turn_org.json
}

resource "aws_ecs_task_definition" "turn" {
  count = local.turn_image_digest == null ? 0 : 1

  family                   = local.turn_name
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.turn_task_cpu
  memory                   = var.turn_task_memory
  execution_role_arn       = aws_iam_role.turn_execution.arn
  task_role_arn            = aws_iam_role.turn_unscoped.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }

  ephemeral_storage {
    size_in_gib = var.turn_task_ephemeral_storage_gib
  }

  container_definitions = jsonencode([
    {
      name       = local.turn_container
      image      = "${aws_ecr_repository.turn_runtime.repository_url}@${local.turn_image_digest}"
      essential  = true
      entryPoint = ["python", "-m", "omnissiah.cloud.turn_task.entrypoint"]
      environment = [
        { name = "SESSIONS_BUCKET", value = aws_s3_bucket.sessions.id },
        { name = "LEASE_TABLE", value = aws_dynamodb_table.expiring["locks"].name },
        { name = "AGENT_QUEUE_PREFIX", value = local.agent_queue_prefix },
        { name = "BEDROCK_OPUS_MODEL", value = var.bedrock_models.opus },
        { name = "BEDROCK_FABLE_MODEL", value = var.bedrock_models.fable },
        { name = "CONFIG_BUCKET", value = aws_s3_bucket.config.id },
        { name = "REGISTRY_TABLE", value = aws_dynamodb_table.durable["registry"].name },
        { name = "OMNISSIAH_MODEL_INVOCATION_ENABLED", value = tostring(var.model_invocation_enabled) },
        { name = "MODEL_ROLE_ARN", value = aws_iam_role.turn_model.arn },
      ]
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = aws_cloudwatch_log_group.turns.name
          awslogs-region        = var.aws_region
          awslogs-stream-prefix = local.turn_container
        }
      }
    }
  ])

  depends_on = [aws_iam_role_policy.turn_execution]
}
