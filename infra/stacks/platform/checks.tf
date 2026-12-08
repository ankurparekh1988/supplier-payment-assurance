# The environment stays on the Consumption plan: no dedicated workload profiles, no virtual
# network, no private endpoints. Any of those would bill while idle, which the window's cost
# model doesn't allow. Checked on every plan; the A1 snapshot checks the live environment.
check "consumption_only" {
  assert {
    condition = (
      length(azurerm_container_app_environment.this.workload_profile) == 0
      && azurerm_container_app_environment.this.infrastructure_subnet_id == null
      && azurerm_container_app_environment.this.internal_load_balancer_enabled != true
    )
    error_message = "The Container Apps environment must be Consumption-only: no workload profiles, subnet or internal load balancer."
  }
}

# A failed maintenance execution (a sweep or poison publication that didn't complete) pages
# the owner. The metric's name and dimension are confirmed on the live environment before
# the alert is relied on; a nonterminal row's age has no metric yet and is checked by the
# workflow's drain instead.
resource "azurerm_monitor_metric_alert" "failed_sweep" {
  count = local.with_image ? 1 : 0

  name                = "alert-${var.name_prefix}-sweep-failed"
  resource_group_name = data.azurerm_resource_group.window.name
  scopes              = [azurerm_container_app_job.this["maintenance"].id]
  description         = "A maintenance (sweep) execution failed."
  severity            = 1
  frequency           = "PT5M"
  window_size         = "PT15M"

  criteria {
    metric_namespace = "Microsoft.App/jobs"
    metric_name      = var.failed_execution_metric
    aggregation      = "Total"
    operator         = "GreaterThan"
    threshold        = 0

    dimension {
      name     = "Status"
      operator = "Include"
      values   = ["Failed"]
    }
  }

  action {
    action_group_id = azurerm_monitor_action_group.window.id
  }

  tags = local.tags
}
