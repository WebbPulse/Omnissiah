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

run "the_turn_runtime_repository_is_immutable_and_scanned" {
  command = plan

  assert {
    condition     = aws_ecr_repository.turn_runtime.name == "omnissiah-turn-runtime"
    error_message = "The repository name must start with the name prefix, which is all the deploy role may push to."
  }

  assert {
    condition     = aws_ecr_repository.turn_runtime.image_tag_mutability == "IMMUTABLE"
    error_message = "Commit-SHA tags must be immutable, so a deployed tag always names the image that was tested."
  }

  assert {
    condition     = aws_ecr_repository.turn_runtime.image_scanning_configuration[0].scan_on_push
    error_message = "Every pushed image must be scanned."
  }

  assert {
    condition     = aws_ecr_repository.turn_runtime.encryption_configuration[0].encryption_type == "AES256"
    error_message = "The repository must be encrypted at rest without a billed customer-managed key."
  }

  assert {
    condition     = !aws_ecr_repository.turn_runtime.force_delete
    error_message = "Destroying the repository must not silently delete its images."
  }
}

run "the_lifecycle_policy_keeps_a_handful_of_images" {
  command = plan

  assert {
    condition     = aws_ecr_lifecycle_policy.turn_runtime.repository == "omnissiah-turn-runtime"
    error_message = "The lifecycle policy must govern the turn-runtime repository."
  }

  assert {
    condition = anytrue([
      for rule in jsondecode(aws_ecr_lifecycle_policy.turn_runtime.policy).rules :
      rule.selection.tagStatus == "tagged" && rule.selection.countType == "imageCountMoreThan" && rule.selection.countNumber == 10 && rule.action.type == "expire"
    ])
    error_message = "Tagged images beyond the newest ten must expire."
  }

  assert {
    condition = anytrue([
      for rule in jsondecode(aws_ecr_lifecycle_policy.turn_runtime.policy).rules :
      rule.selection.tagStatus == "untagged" && rule.selection.countType == "sinceImagePushed" && rule.selection.countNumber == 1
    ])
    error_message = "Untagged images must expire after a day."
  }

  assert {
    condition     = length(distinct([for rule in jsondecode(aws_ecr_lifecycle_policy.turn_runtime.policy).rules : rule.rulePriority])) == length(jsondecode(aws_ecr_lifecycle_policy.turn_runtime.policy).rules)
    error_message = "Lifecycle rule priorities must be unique."
  }
}

run "the_repository_url_is_exposed_for_the_turn_task" {
  command = plan

  override_resource {
    target          = aws_ecr_repository.turn_runtime
    override_during = plan
    values = {
      repository_url = "123456789012.dkr.ecr.us-west-2.amazonaws.com/omnissiah-turn-runtime"
    }
  }

  assert {
    condition     = output.turn_image_repository_url == "123456789012.dkr.ecr.us-west-2.amazonaws.com/omnissiah-turn-runtime"
    error_message = "turn_image_repository_url must be the repository URL the turn task pulls from."
  }

  assert {
    condition     = output.turn_image_repository_name == "omnissiah-turn-runtime"
    error_message = "turn_image_repository_name must name the repository the deploy workflow pushes to."
  }
}

run "the_retained_count_is_configurable" {
  command = plan

  variables {
    turn_image_retained_count = 5
  }

  assert {
    condition = anytrue([
      for rule in jsondecode(aws_ecr_lifecycle_policy.turn_runtime.policy).rules :
      rule.selection.countType == "imageCountMoreThan" && rule.selection.countNumber == 5
    ])
    error_message = "turn_image_retained_count must set how many tagged images remain."
  }
}

run "rejects_retaining_a_single_image" {
  command = plan

  variables {
    turn_image_retained_count = 1
  }

  expect_failures = [var.turn_image_retained_count]
}
