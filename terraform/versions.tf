terraform {
  required_version = ">= 1.10, < 2.0"

  required_providers {
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.7"
    }
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.46"
    }
    stripe = {
      source  = "stripe/stripe"
      version = "0.4.0"
    }
  }
}
