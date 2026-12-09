output "action_group_id" {
  description = "Action group the alerts use, for other alerts to share."
  value       = azurerm_monitor_action_group.this.id
}

output "budget_resource_groups" {
  description = "Resource groups the budget is filtered to; empty when it covers the subscription."
  value = flatten([
    for f in azurerm_consumption_budget_subscription.this.filter : [
      for d in f.dimension : d.values if d.name == "ResourceGroupName"
    ]
  ])
}

output "budget_id" {
  description = "Resource ID of the budget."
  value       = azurerm_consumption_budget_subscription.this.id
}

output "budget_alerts" {
  description = "Each budget alert: its type, its percentage, and the amount that triggers it."
  value = [
    for n in azurerm_consumption_budget_subscription.this.notification : {
      type      = n.threshold_type
      threshold = n.threshold
      amount    = n.threshold * azurerm_consumption_budget_subscription.this.amount / 100
    }
  ]
}
