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
