locals {
  bedrock_budget_notifications = var.budget_alert_email == null ? {} : {
    actual_80    = { threshold = 80, type = "ACTUAL" }
    forecast_100 = { threshold = 100, type = "FORECASTED" }
  }
}

resource "aws_budgets_budget" "bedrock" {
  name         = "${var.name_prefix}-bedrock-monthly"
  budget_type  = "COST"
  limit_amount = format("%.2f", var.bedrock_monthly_budget_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  cost_filter {
    name   = "Service"
    values = ["Amazon Bedrock"]
  }

  dynamic "notification" {
    for_each = local.bedrock_budget_notifications

    content {
      comparison_operator        = "GREATER_THAN"
      threshold                  = notification.value.threshold
      threshold_type             = "PERCENTAGE"
      notification_type          = notification.value.type
      subscriber_email_addresses = [var.budget_alert_email]
    }
  }
}
