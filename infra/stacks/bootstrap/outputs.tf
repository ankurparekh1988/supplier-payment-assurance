output "window_resource_group_name" {
  description = "The window's resource group, kept between windows."
  value       = azurerm_resource_group.window.name
}

output "window_resource_group_id" {
  description = "The window's resource group ID."
  value       = azurerm_resource_group.window.id
}

output "state_storage_account_name" {
  description = "Account holding Terraform state and release manifests."
  value       = module.state.storage_account_name
}

output "data_storage_account_name" {
  description = "Account holding checkpoints, their status and reference data."
  value       = module.data.storage_account_name
}

output "data_blob_endpoint" {
  description = "Blob endpoint of the data account (SPA_STORE_ACCOUNT_URL)."
  value       = module.data.blob_endpoint
}

output "identity_client_ids" {
  description = "Client ID of each workflow identity, by role."
  value       = { for role, identity in module.identity : role => identity.client_id }
}

output "identity_principal_ids" {
  description = "Object ID of each workflow identity, by role: database principal mappings."
  value       = { for role, identity in module.identity : role => identity.principal_id }
}

output "federated_subjects" {
  description = "Exact OIDC subjects each identity trusts."
  value       = { for role, identity in module.identity : role => identity.federated_subjects }
}

output "state_resource_group_name" {
  description = "Resource group holding the state account."
  value       = azurerm_resource_group.bootstrap.name
}

output "state_container_name" {
  description = "Container holding each deployment's state."
  value       = module.state.container_name
}

output "operator_state_container_name" {
  description = "Container only the operator may read."
  value       = module.state.operator_container_name
}

output "ledger" {
  description = "The spend ledger, as the platform's ledger variable takes it (no secrets)."
  value = {
    table_id               = local.ledger_table
    table_endpoint         = trimsuffix(module.ledger.table_endpoint, "/")
    table_name             = "spendledger"
    snapshot_container_id  = local.ledger_snapshots
    snapshot_container_url = "${module.ledger.blob_endpoint}ledger-snapshots"
    owner_object_id        = var.operator_object_id
  }
}
