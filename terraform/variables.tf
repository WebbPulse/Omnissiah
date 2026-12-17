variable "aws_region" {
  description = "AWS region every regional resource is created in."
  type        = string
  default     = "us-west-2"

  validation {
    condition     = can(regex("^[a-z]{2}(-[a-z]+)+-[0-9]$", var.aws_region))
    error_message = "aws_region must be an AWS region code such as us-west-2."
  }
}

variable "environment" {
  description = "Environment this root deploys, one per AWS account. It is also the GitHub Environment whose workflow jobs may assume the deploy role."
  type        = string

  validation {
    condition     = contains(["staging", "production"], var.environment)
    error_message = "environment must be staging or production."
  }
}

variable "name_prefix" {
  description = "Prefix for every resource name. The deploy role may only act on ECR repositories, Lambda functions and IAM roles whose names start with <name_prefix>-."
  type        = string
  default     = "omnissiah"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,30}[a-z0-9]$", var.name_prefix))
    error_message = "name_prefix must be 3 to 32 lowercase letters, digits or hyphens, starting with a letter and not ending in a hyphen."
  }
}

variable "github_subject_prefixes" {
  description = "GitHub Actions OIDC subject prefixes of the repository allowed to deploy, without the :environment:<name> suffix. List both the repo:<owner>/<name> form and, when the repository uses immutable subjects, the repo:<owner>@<owner_id>/<name>@<repo_id> form."
  type        = list(string)
  default = [
    "repo:WebbPulse/Omnissiah",
    "repo:WebbPulse@185014056/Omnissiah@1488201237",
  ]

  validation {
    condition     = length(var.github_subject_prefixes) > 0 && alltrue([for prefix in var.github_subject_prefixes : can(regex("^repo:[^/:*?]+/[^/:*?]+$", prefix))])
    error_message = "github_subject_prefixes must hold at least one repo:<owner>/<name> prefix, with no wildcards and no :environment suffix."
  }
}

variable "ingress_throttle_rate_limit" {
  description = "Steady-state requests per second the webhook API accepts across every provider and org, before it answers 429."
  type        = number
  default     = 20

  validation {
    condition     = var.ingress_throttle_rate_limit >= 1 && var.ingress_throttle_rate_limit <= 1000
    error_message = "ingress_throttle_rate_limit must be between 1 and 1000 requests per second."
  }
}

variable "ingress_throttle_burst_limit" {
  description = "Requests the webhook API accepts in a burst above its steady rate."
  type        = number
  default     = 50

  validation {
    condition     = floor(var.ingress_throttle_burst_limit) == var.ingress_throttle_burst_limit && var.ingress_throttle_burst_limit >= 1 && var.ingress_throttle_burst_limit <= 5000
    error_message = "ingress_throttle_burst_limit must be a whole number between 1 and 5000."
  }
}

variable "ingress_message_retention_seconds" {
  description = "How long an enqueued webhook change waits for the router before SQS drops it."
  type        = number
  default     = 345600

  validation {
    condition     = floor(var.ingress_message_retention_seconds) == var.ingress_message_retention_seconds && var.ingress_message_retention_seconds >= 60 && var.ingress_message_retention_seconds <= 1209600
    error_message = "ingress_message_retention_seconds must be a whole number of seconds between 60 and 1209600 (14 days)."
  }
}

variable "ingress_log_retention_days" {
  description = "Days the webhook ingress Lambda's logs are kept."
  type        = number
  default     = 14

  validation {
    condition     = contains([1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365], var.ingress_log_retention_days)
    error_message = "ingress_log_retention_days must be a CloudWatch Logs retention period up to 365 days."
  }
}

variable "router_log_retention_days" {
  description = "Days the router Lambda's logs are kept."
  type        = number
  default     = 14

  validation {
    condition     = contains([1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365], var.router_log_retention_days)
    error_message = "router_log_retention_days must be a CloudWatch Logs retention period up to 365 days."
  }
}

variable "registry_sync_schedule" {
  description = "EventBridge schedule expression on which the router syncs each turn org's SME registry with its tracker and manifest."
  type        = string
  default     = "rate(15 minutes)"

  validation {
    condition     = can(regex("^(rate|cron)\\(.+\\)$", var.registry_sync_schedule))
    error_message = "registry_sync_schedule must be an EventBridge rate(...) or cron(...) expression."
  }
}

variable "github_app_id" {
  description = "ID or client ID of the GitHub App the agents act as, whose private key is the github-app-private-key secret. The router reads pull requests' files as this App to route them by path. Empty routes pull requests by repository alone."
  type        = string
  default     = "6113810"

  validation {
    condition     = can(regex("^([0-9]+|Iv[0-9A-Za-z.]+)?$", var.github_app_id))
    error_message = "github_app_id must be empty, a numeric App ID or an Iv-prefixed client ID."
  }
}

variable "turn_image_digest" {
  description = "Digest (sha256:<64 hex>) of the turn-runtime image in the turn_runtime ECR repository (OMNI-55) to pin the SME turn task to. Null by default: in staging the task definition then seeds from the newest pushed image, and the deploy workflow registers a revision pinned to each commit's image. The task definition exists only once an image is known."
  type        = string
  default     = null

  validation {
    condition     = var.turn_image_digest == null || can(regex("^sha256:[0-9a-f]{64}$", var.turn_image_digest))
    error_message = "turn_image_digest must be an image digest, sha256: followed by 64 lowercase hex digits."
  }
}

variable "turn_task_cpu" {
  description = "Fargate CPU units for one SME turn task."
  type        = number
  default     = 2048

  validation {
    condition     = contains([1024, 2048, 4096, 8192, 16384], var.turn_task_cpu)
    error_message = "turn_task_cpu must be a Fargate CPU size of 1024, 2048, 4096, 8192 or 16384."
  }
}

variable "turn_task_memory" {
  description = "Fargate memory in MiB for one SME turn task; it must be a size Fargate allows for turn_task_cpu."
  type        = number
  default     = 8192

  validation {
    condition     = floor(var.turn_task_memory / 1024) * 1024 == var.turn_task_memory && var.turn_task_memory >= 2048 && var.turn_task_memory <= 122880
    error_message = "turn_task_memory must be a whole number of GiB, in MiB, between 2048 and 122880."
  }
}

variable "turn_task_ephemeral_storage_gib" {
  description = "Ephemeral storage in GiB for one SME turn task, which holds the restored session and the SME's repository clones."
  type        = number
  default     = 100

  validation {
    condition     = floor(var.turn_task_ephemeral_storage_gib) == var.turn_task_ephemeral_storage_gib && var.turn_task_ephemeral_storage_gib >= 21 && var.turn_task_ephemeral_storage_gib <= 200
    error_message = "turn_task_ephemeral_storage_gib must be a whole number between 21 and 200."
  }
}

variable "turn_log_retention_days" {
  description = "Days the SME turn task's logs are kept."
  type        = number
  default     = 14

  validation {
    condition     = contains([1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365], var.turn_log_retention_days)
    error_message = "turn_log_retention_days must be a CloudWatch Logs retention period up to 365 days."
  }
}

variable "turn_org_ids" {
  description = "Orgs that may run SME turns here, beyond each environment's own dogfood orgs. Each gets its own task role, tagged with its org_id, so a turn can reach only that org's sessions and queues."
  type        = set(string)
  default     = []

  validation {
    condition     = alltrue([for org_id in var.turn_org_ids : can(regex("^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$", org_id))])
    error_message = "Each turn_org_ids entry must be an org id: a letter or digit, then up to 63 letters, digits, underscores or hyphens."
  }
}

variable "bedrock_models" {
  description = "Bedrock cross-region inference profile ids the turn task runs each SME model on."
  type = object({
    opus  = string
    fable = string
  })
  default = {
    opus  = "us.anthropic.claude-opus-5-5"
    fable = "us.anthropic.claude-fable-5-2"
  }

  validation {
    condition     = alltrue([for model in values(var.bedrock_models) : can(regex("^(us|global)\\.anthropic\\.claude-[a-z0-9-]+$", model))])
    error_message = "Each bedrock_models entry must be a us. or global. Anthropic inference profile id such as us.anthropic.claude-opus-5-5."
  }
}

variable "model_invocation_enabled" {
  description = "Whether the router starts SME turns and the turn task calls Bedrock, set as OMNISSIAH_MODEL_INVOCATION_ENABLED. Off by default so no environment spends model tokens until it is turned on deliberately; Bedrock access stays wired either way."
  type        = bool
  default     = false
}

variable "stripe_api_key" {
  description = "Restricted Stripe key the stripe provider manages Hosted Omnissiah's billing objects with: test mode on staging, live mode on production, for account acct_1UkxkMIJAqfPXhJd. Set by hand as a sensitive workspace variable, never committed. Null leaves Stripe billing and its tenant foundation unmanaged."
  type        = string
  default     = null
  sensitive   = true

  validation {
    condition     = var.stripe_api_key == null || can(regex("^rk_(test|live)_[0-9A-Za-z]+$", coalesce(var.stripe_api_key, "rk_test_x")))
    error_message = "stripe_api_key must be a restricted Stripe key, rk_test_ or rk_live_, never a standard secret key."
  }
}

variable "stripe_live_enabled" {
  description = "Whether production creates live-mode Stripe objects. It stays false until OWN-6 activates the Stripe account and the staging billing flow has passed; staging manages its test-mode objects whenever stripe_api_key is set."
  type        = bool
  default     = false
}

variable "bedrock_monthly_budget_usd" {
  description = "Monthly Amazon Bedrock spend, in USD, that the account's Bedrock cost budget alerts against."
  type        = number
  default     = 5

  validation {
    condition     = var.bedrock_monthly_budget_usd > 0 && var.bedrock_monthly_budget_usd <= 1000
    error_message = "bedrock_monthly_budget_usd must be more than 0 and at most 1000."
  }
}

variable "budget_alert_email" {
  description = "Address the Bedrock cost budget emails at 80% of actual and 100% of forecast spend: the account's owner email from the AWS Organization, set as a workspace variable. Null creates the budget without notifications."
  type        = string
  default     = null

  validation {
    condition     = var.budget_alert_email == null || can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", var.budget_alert_email))
    error_message = "budget_alert_email must be null or an email address."
  }
}

variable "stripe_sme_monthly_unit_amount" {
  description = "Monthly price of one SME in US cents, from the pricing decision on OWN-12 (formerly OMNI-120). Null creates no price until that decision is recorded."
  type        = number
  default     = null

  validation {
    condition     = var.stripe_sme_monthly_unit_amount == null || (floor(coalesce(var.stripe_sme_monthly_unit_amount, 1)) == coalesce(var.stripe_sme_monthly_unit_amount, 1) && coalesce(var.stripe_sme_monthly_unit_amount, 1) > 0)
    error_message = "stripe_sme_monthly_unit_amount must be a positive whole number of cents, or null."
  }
}

variable "status_page_enabled" {
  description = "Whether this environment publishes the Hosted Omnissiah status page: its S3 bucket, CloudFront distribution, generator Lambda and incidents table. Null follows the environment, publishing on production only. Staging may not publish it, because its page would sit on a bare CloudFront host that the staging access gate cannot cover until Omnissiah has a domain (OMNI-482)."
  type        = bool
  default     = null

  validation {
    condition     = var.status_page_enabled != true || var.environment == "production"
    error_message = "status_page_enabled may be true only on production: the staging status page cannot be gated until Omnissiah has a domain (OMNI-482)."
  }
}
