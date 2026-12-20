output "window_resource_group_name" {
  value = module.bootstrap.window_resource_group_name
}

output "window_resource_group_id" {
  value = module.bootstrap.window_resource_group_id
}

output "state_storage_account_name" {
  value = module.bootstrap.state_storage_account_name
}

output "data_storage_account_name" {
  value = module.bootstrap.data_storage_account_name
}

output "data_blob_endpoint" {
  value = module.bootstrap.data_blob_endpoint
}

output "identity_client_ids" {
  value = module.bootstrap.identity_client_ids
}

output "identity_principal_ids" {
  value = module.bootstrap.identity_principal_ids
}

output "federated_subjects" {
  value = module.bootstrap.federated_subjects
}

output "state_resource_group_name" {
  value = module.bootstrap.state_resource_group_name
}

output "state_container_name" {
  value = module.bootstrap.state_container_name
}

output "operator_state_container_name" {
  value = module.bootstrap.operator_state_container_name
}

output "ledger" {
  value = module.bootstrap.ledger
}

output "ledger_scopes" {
  value = module.bootstrap.ledger_scopes
}

output "queue_worker_role_id" {
  value = module.bootstrap.queue_worker_role_id
}
