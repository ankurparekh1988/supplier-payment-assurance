output "action_group_id" {
  description = "Action group the alerts use, for other alerts to share."
  value       = azurerm_monitor_action_group.this.id
}

output "budget_id" {
  description = "Resource ID of the budget."
  value       = azurerm_consumption_budget_subscription.this.id
}
