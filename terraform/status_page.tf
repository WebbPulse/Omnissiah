locals {
  status_page_enabled = var.status_page_enabled != null ? var.status_page_enabled : var.environment == "production"

  status_page_name = "${var.name_prefix}-status-${local.account_id}"

  status_page_bootstrap_handler = <<-PYTHON
    """Placeholder until the deploy workflow ships the real status page generator."""


    def handler(event, context):
        """Render nothing and refuse operator requests until the real code is deployed."""
        del context
        if isinstance(event, dict) and "requestContext" in event:
            return {"statusCode": 503, "headers": {"content-type": "application/json"}, "body": "{\"message\": \"not deployed\"}"}
        return None
  PYTHON

  status_page_components = {
    webhooks = {
      name        = "Webhook ingress"
      description = "Receiving GitHub, Linear and Standupless webhooks."
      position    = 1
      alarm_arns  = [aws_cloudwatch_metric_alarm.dead_letters["ingress"].arn]
    }
    turns = {
      name        = "Turn scheduling"
      description = "Routing changes to SMEs and starting their turns."
      position    = 2
      alarm_arns = [
        aws_cloudwatch_metric_alarm.router_errors.arn,
        aws_cloudwatch_metric_alarm.dead_letters["agents"].arn,
        aws_cloudwatch_metric_alarm.dead_letters["wakes"].arn,
      ]
    }
  }
}

data "archive_file" "status_page_bootstrap" {
  type        = "zip"
  output_path = "${path.root}/.terraform/status-page-bootstrap.zip"

  source {
    filename = "webbpulse/__init__.py"
    content  = ""
  }

  source {
    filename = "webbpulse/status_page/__init__.py"
    content  = ""
  }

  source {
    filename = "webbpulse/status_page/handler.py"
    content  = local.status_page_bootstrap_handler
  }
}

module "status_page" {
  source = "git::https://github.com/WebbPulse/terraform-aws-platform-modules.git//modules/status-page?ref=04f2983fb6c17a2926112e762693f6cc8a427e18"

  count = local.status_page_enabled ? 1 : 0

  name       = local.status_page_name
  title      = "Hosted Omnissiah status"
  components = local.status_page_components

  generator = {
    code = {
      filename         = data.archive_file.status_page_bootstrap.output_path
      source_code_hash = data.archive_file.status_page_bootstrap.output_base64sha256
    }
  }

  incidents_deletion_protection = var.environment == "production"
}

moved {
  from = module.status_page
  to   = module.status_page[0]
}

output "status_page_url" {
  description = "Public URL of the Hosted Omnissiah status page, or null where the page is not published."
  value       = one(module.status_page[*].page_url)
}

output "status_page_generator_function_name" {
  description = "Name of the status page generator Lambda, which the deploy workflow updates with the real generator code, or null where the page is not published."
  value       = one(module.status_page[*].function_name)
}

output "status_page_operator_endpoint_url" {
  description = "IAM-authenticated Function URL operators post incident notes to, signed with SigV4 by a principal holding status_page_operator_policy_json, or null where the page is not published."
  value       = one(module.status_page[*].operator_endpoint_url)
}

output "status_page_operator_policy_json" {
  description = "IAM policy to attach to an operator role that posts incident notes to the status page, or null where the page is not published."
  value       = one(module.status_page[*].operator_policy_json)
}
