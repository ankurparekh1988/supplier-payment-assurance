output "storage_account_id" {
  description = "Resource ID of the account."
  value       = azurerm_storage_account.this.id
}

output "storage_account_name" {
  description = "Name of the account."
  value       = azurerm_storage_account.this.name
}

output "blob_endpoint" {
  description = "The account's blob endpoint."
  value       = azurerm_storage_account.this.primary_blob_endpoint
}

output "table_endpoint" {
  description = "The account's table endpoint."
  value       = azurerm_storage_account.this.primary_table_endpoint
}

output "container_ids" {
  description = "Resource IDs of the containers, by name: role assignment scopes."
  value       = { for name, container in azurerm_storage_container.this : name => container.id }
}

output "table_ids" {
  description = "Resource IDs of the tables, by name."
  value       = { for name, table in azurerm_storage_table.this : name => table.id }
}
