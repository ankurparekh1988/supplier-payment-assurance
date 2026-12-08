# What the workflows read: the hosted maintenance target, the principals to map, and names.

output "hosted_target" {
  description = "The approved server for spa.db.maintain --hosted: written to the deployment-outputs file."
  value = {
    server_id = azurerm_postgresql_flexible_server.this.id
    fqdn      = azurerm_postgresql_flexible_server.this.fqdn
    port      = 5432
    database  = azurerm_postgresql_flexible_server_database.spa.name
    epoch     = var.window_epoch
  }
}

output "server_name" {
  description = "The database server's name, for the scratch verification database."
  value       = azurerm_postgresql_flexible_server.this.name
}

output "runtime_principals" {
  description = "Object ID of each runtime identity, by its database role: SPA_PROVISION_ENTRA_PRINCIPALS."
  value = {
    for name, identity in azurerm_user_assigned_identity.runtime :
    local.runtime[name].role => identity.principal_id
  }
}

output "registry_name" {
  description = "Registry the tested image is imported into."
  value       = azurerm_container_registry.this.name
}

output "key_vault_name" {
  description = "Vault the open workflow sets the keys in."
  value       = azurerm_key_vault.this.name
}

output "runtime_principal_ids" {
  description = "Object ID of each runtime identity, by name: secret-level grants."
  value       = { for name, identity in azurerm_user_assigned_identity.runtime : name => identity.principal_id }
}

output "api_name" {
  description = "The API's container app, once the image exists."
  value       = local.with_image ? azurerm_container_app.api[0].name : null
}

output "job_names" {
  description = "The jobs, once the image exists."
  value = merge(
    { for name, job in azurerm_container_app_job.this : name => job.name },
    { for name, job in azurerm_container_app_job.probe : "probe-${local.runtime[name].role}" => job.name },
  )
}

output "runtime_client_ids" {
  description = "Client ID of each runtime identity, by its database role: the probe's SPA_AZURE_CLIENT_ID."
  value = {
    for name, identity in azurerm_user_assigned_identity.runtime :
    local.runtime[name].role => identity.client_id
  }
}

output "resource_group_name" {
  description = "The window's resource group."
  value       = data.azurerm_resource_group.window.name
}

output "inventory" {
  description = "Every resource this window created, for the deletion proof and the reaper."
  value = sort(compact(concat(
    [for identity in azurerm_user_assigned_identity.runtime : identity.id],
    [
      azurerm_storage_account.window.id,
      azurerm_container_registry.this.id,
      azurerm_key_vault.this.id,
      azurerm_log_analytics_workspace.this.id,
      azurerm_application_insights.this.id,
      azurerm_postgresql_flexible_server.this.id,
      azurerm_container_app_environment.this.id,
      azurerm_monitor_action_group.window.id,
      azurerm_monitor_metric_alert.database_storage.id,
    ],
    [for app in azurerm_container_app.api : app.id],
    [for job in azurerm_container_app_job.this : job.id],
    [for job in azurerm_container_app_job.probe : job.id],
    [for alert in azurerm_monitor_metric_alert.failed_sweep : alert.id],
  )))
}
