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

  mock_resource "aws_cloudwatch_metric_alarm" {
    defaults = {
      arn = "arn:aws:cloudwatch:us-west-2:123456789012:alarm:omnissiah-mock"
    }
  }
}

mock_provider "stripe" {}

override_resource {
  target          = aws_apigatewayv2_stage.ingress
  override_during = plan
  values = {
    invoke_url = "https://abc123.execute-api.us-west-2.amazonaws.com/"
  }
}

variables {
  environment = "staging"
}

run "staging_leaves_stripe_unmanaged_until_its_key_is_set" {
  command = plan

  assert {
    condition     = length(module.stripe_billing) == 0 && length(module.tenant_foundation) == 0
    error_message = "Without stripe_api_key, staging must plan no Stripe objects and no tenant foundation."
  }

  assert {
    condition     = output.stripe_portal_configuration_id == null && length(output.stripe_price_ids) == 0
    error_message = "The Stripe outputs must be empty while billing is unmanaged."
  }
}

run "staging_manages_test_mode_objects_once_its_key_is_set" {
  command = plan

  variables {
    stripe_api_key = "rk_test_mock"
  }

  assert {
    condition     = length(module.stripe_billing) == 1 && length(module.tenant_foundation) == 1
    error_message = "With a test-mode key, staging must manage its Stripe objects and tenant foundation."
  }

  assert {
    condition     = module.stripe_billing[0].stripe_account_id == "acct_1UkxkMIJAqfPXhJd"
    error_message = "Billing must target Hosted Omnissiah's Stripe account."
  }

  assert {
    condition     = module.tenant_foundation[0].stripe_webhook_url == "https://abc123.execute-api.us-west-2.amazonaws.com/billing/stripe/webhook"
    error_message = "The webhook must point at the shared billing route on the ingress API."
  }

  assert {
    condition     = module.tenant_foundation[0].stripe_webhook_secret_parameter_name == "/omnissiah/staging/stripe/webhook-signing-secret"
    error_message = "The signing secret must go to the tenant foundation's parameter."
  }

  assert {
    condition     = length(output.stripe_price_ids) == 0
    error_message = "No price may be created before the pricing decision sets an amount."
  }
}

run "a_set_amount_creates_the_per_sme_monthly_price" {
  command = plan

  variables {
    stripe_api_key                 = "rk_test_mock"
    stripe_sme_monthly_unit_amount = 2500
  }

  assert {
    condition     = length(output.stripe_price_ids) == 1 && contains(keys(output.stripe_price_ids), "sme_monthly")
    error_message = "A set amount must create exactly the per-SME monthly price."
  }
}

run "production_creates_no_live_objects_until_enabled" {
  command = plan

  variables {
    environment    = "production"
    stripe_api_key = "rk_live_mock"
  }

  assert {
    condition     = length(module.stripe_billing) == 0 && length(module.tenant_foundation) == 0
    error_message = "Production must create no live Stripe objects while stripe_live_enabled is false."
  }
}

run "production_manages_live_objects_once_enabled" {
  command = plan

  variables {
    environment         = "production"
    stripe_api_key      = "rk_live_mock"
    stripe_live_enabled = true
  }

  assert {
    condition     = length(module.stripe_billing) == 1
    error_message = "Production must manage its live Stripe objects once stripe_live_enabled is true."
  }
}

run "a_standard_secret_key_is_refused" {
  command = plan

  variables {
    stripe_api_key = "sk_test_mock"
  }

  expect_failures = [var.stripe_api_key]
}
