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

variable "github_app_id" {
  description = "ID or client ID of the GitHub App the agents act as, whose private key is the github-app-private-key secret. The router reads pull requests' files as this App to route them by path. Empty routes pull requests by repository alone."
  type        = string
  default     = "6113810"

  validation {
    condition     = can(regex("^([0-9]+|Iv[0-9A-Za-z.]+)?$", var.github_app_id))
    error_message = "github_app_id must be empty, a numeric App ID or an Iv-prefixed client ID."
  }
}
