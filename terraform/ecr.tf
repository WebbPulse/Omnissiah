variable "turn_image_retained_count" {
  description = "Tagged turn-runtime images the ECR repository keeps; older ones expire, so storage stays near zero."
  type        = number
  default     = 10

  validation {
    condition     = floor(var.turn_image_retained_count) == var.turn_image_retained_count && var.turn_image_retained_count >= 2 && var.turn_image_retained_count <= 100
    error_message = "turn_image_retained_count must be a whole number between 2 and 100, so a rollback target always remains."
  }
}

locals {
  turn_image_lifecycle_policy = {
    rules = [
      {
        rulePriority = 1
        description  = "Expire untagged layers left by interrupted pushes after a day."
        selection = {
          tagStatus   = "untagged"
          countType   = "sinceImagePushed"
          countUnit   = "days"
          countNumber = 1
        }
        action = {
          type = "expire"
        }
      },
      {
        rulePriority = 2
        description  = "Keep the newest ${var.turn_image_retained_count} commit images."
        selection = {
          tagStatus      = "tagged"
          tagPatternList = ["*"]
          countType      = "imageCountMoreThan"
          countNumber    = var.turn_image_retained_count
        }
        action = {
          type = "expire"
        }
      },
    ]
  }
}

resource "aws_ecr_repository" "turn_runtime" {
  name                 = "${var.name_prefix}-turn-runtime"
  image_tag_mutability = "IMMUTABLE"
  force_delete         = false

  image_scanning_configuration {
    scan_on_push = true
  }

  encryption_configuration {
    encryption_type = "AES256"
  }
}

resource "aws_ecr_lifecycle_policy" "turn_runtime" {
  repository = aws_ecr_repository.turn_runtime.name
  policy     = jsonencode(local.turn_image_lifecycle_policy)
}

output "turn_image_repository_url" {
  description = "URL of the ECR repository the deploy workflow pushes the turn-runtime image to, tagged with the commit SHA. The turn task's image is <url>:<sha>."
  value       = aws_ecr_repository.turn_runtime.repository_url
}

output "turn_image_repository_name" {
  description = "Name of the ECR repository holding the turn-runtime image, for the deploy workflow."
  value       = aws_ecr_repository.turn_runtime.name
}
