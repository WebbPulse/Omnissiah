locals {
  stripe_account_id = "acct_1UkxkMIJAqfPXhJd"
  stripe_live_mode  = var.environment == "production"
  stripe_enabled    = nonsensitive(var.stripe_api_key != null) && (!local.stripe_live_mode || var.stripe_live_enabled)

  stripe_products = {
    hosted = {
      name        = "Hosted Omnissiah"
      description = "Event-driven SME orchestrator agents, hosted by WebbPulse."
      tax_code    = "txcd_10103001"
      unit_label  = "SME"
    }
  }

  stripe_prices = var.stripe_sme_monthly_unit_amount == null ? {} : {
    sme_monthly = {
      product      = "hosted"
      nickname     = "Hosted Omnissiah, per SME, monthly"
      unit_amount  = var.stripe_sme_monthly_unit_amount
      lookup_key   = "hosted_sme_monthly"
      tax_behavior = "exclusive"
      recurring    = { interval = "month" }
    }
  }

  stripe_webhook_events = [
    "checkout.session.completed",
    "customer.subscription.created",
    "customer.subscription.updated",
    "customer.subscription.deleted",
    "customer.subscription.trial_will_end",
    "invoice.paid",
    "invoice.payment_failed",
  ]
}

module "tenant_foundation" {
  source = "git::https://github.com/WebbPulse/terraform-aws-platform-modules.git//modules/tenant-foundation?ref=de62738019fb49c94f54d0a4b6b87fe509e86048"
  count  = local.stripe_enabled ? 1 : 0

  product      = var.name_prefix
  environment  = var.environment
  api_base_url = trimsuffix(aws_apigatewayv2_stage.ingress.invoke_url, "/")
}

module "stripe_billing" {
  source = "git::https://github.com/WebbPulse/terraform-aws-platform-modules.git//modules/stripe-billing?ref=de62738019fb49c94f54d0a4b6b87fe509e86048"
  count  = local.stripe_enabled ? 1 : 0

  product           = var.name_prefix
  environment       = var.environment
  stripe_account_id = local.stripe_account_id
  live_mode         = local.stripe_live_mode

  stripe_webhook_url                   = module.tenant_foundation[0].stripe_webhook_url
  stripe_webhook_secret_parameter_name = module.tenant_foundation[0].stripe_webhook_secret_parameter_name
  webhook_events                       = local.stripe_webhook_events

  products = local.stripe_products
  prices   = local.stripe_prices

  portal = {
    headline = "Manage your Hosted Omnissiah subscription"
    cancel = {
      mode                 = "at_period_end"
      proration_behavior   = "none"
      cancellation_reasons = ["customer_service", "low_quality", "missing_features", "other", "switched_service", "too_complex", "too_expensive", "unused"]
    }
  }
}

output "stripe_portal_configuration_id" {
  description = "Customer portal configuration the app passes when it creates a portal session, or null while Stripe billing is unmanaged in this environment."
  value       = local.stripe_enabled ? module.stripe_billing[0].portal_configuration_id : null
}

output "stripe_price_ids" {
  description = "Stripe price ids by price key, empty while Stripe billing is unmanaged in this environment or no price is set."
  value       = local.stripe_enabled ? module.stripe_billing[0].price_ids : {}
}
