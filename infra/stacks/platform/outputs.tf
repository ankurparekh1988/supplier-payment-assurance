# What the workflows read: the hosted maintenance target, the principals to map, and names.

output "hosted_target" {
  description = "The approved server for spa.db.maintain --hosted: written to the deployment-outputs file."
  value = {
    server_id = azurerm_postgresql_flexible_server.this.id
    fqdn      = azurerm_postgresql_flexible_server.this.fqdn
    port      = 5432
    database  = azurerm_postgresql_flexible_server_database.spa.name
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

output "api_url" {
  description = "The API's public URL, once the image exists: the smoke test's target."
  value       = local.with_image ? "https://${azurerm_container_app.api[0].ingress[0].fqdn}" : null
}

output "ai" {
  description = "The AI endpoints and deployment names for the first-call work; null without the AI control plane. Nothing secret."
  value = var.ai_control_plane ? {
    content_safety_endpoint = azurerm_cognitive_account.ai["safety"].endpoint
    language_endpoint       = azurerm_cognitive_account.ai["language"].endpoint
    openai_endpoint         = azurerm_cognitive_account.ai["openai"].endpoint
    chat_deployment         = azurerm_cognitive_deployment.chat[0].name
    embedding_deployment    = azurerm_cognitive_deployment.embeddings[0].name
  } : null
}

output "job_env_names" {
  description = "Each job's environment variable names, never values: what a settings change reaches."
  value = {
    for name, job in azurerm_container_app_job.this :
    name => sort([for e in job.template[0].container[0].env : e.name])
  }
}
