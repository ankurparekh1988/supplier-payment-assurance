terraform {
  required_version = ">= 1.10"

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 5.8"
    }
  }
}

resource "azurerm_monitor_action_group" "this" {
  name                = var.action_group_name
  resource_group_name = var.resource_group_name
  short_name          = substr(var.action_group_short_name, 0, 12)

  email_receiver {
    name                    = "owner"
    email_address           = var.alert_email
    use_common_alert_schema = true
  }

  tags = var.tags
}

# A budget alerts; it doesn't stop anything. The attended stop and the window limits do.
# In a subscription shared with other projects, it counts only this project's groups.
resource "azurerm_consumption_budget_subscription" "this" {
  name            = var.budget_name
  subscription_id = var.scope_id
  amount          = var.monthly_amount
  time_grain      = "Monthly"

  dynamic "filter" {
    for_each = length(var.resource_group_names) > 0 ? [1] : []
    content {
      dimension {
        name     = "ResourceGroupName"
        operator = "In"
        values   = var.resource_group_names
      }
    }
  }

  time_period {
    # Must be the first of a month; only meaningful at creation, so later plans ignore it.
    start_date = formatdate("YYYY-MM-01'T'00:00:00Z", plantimestamp())
  }

  dynamic "notification" {
    for_each = var.actual_cost_thresholds
    content {
      enabled        = true
      threshold      = notification.value
      threshold_type = "Actual"
      operator       = "GreaterThanOrEqualTo"
      contact_groups = [azurerm_monitor_action_group.this.id]
    }
  }

  notification {
    enabled        = true
    threshold      = var.forecast_cost_threshold
    threshold_type = "Forecasted"
    operator       = "GreaterThanOrEqualTo"
    contact_groups = [azurerm_monitor_action_group.this.id]
  }

  lifecycle {
    ignore_changes = [time_period]
  }
}
