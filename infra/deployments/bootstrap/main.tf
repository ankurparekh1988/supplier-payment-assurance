module "bootstrap" {
  source = "../../stacks/bootstrap"

  location                   = var.location
  location_short             = var.location_short
  name_prefix                = var.name_prefix
  environment                = var.environment
  github_repository          = var.github_repository
  github_owner_id            = var.github_owner_id
  github_repository_id       = var.github_repository_id
  operator_object_id         = var.operator_object_id
  alert_email                = var.alert_email
  monthly_budget             = var.monthly_budget
  state_retention_days       = var.state_retention_days
  checkpoint_retention_days  = var.checkpoint_retention_days
  ledger_worker_principal_id = var.ledger_worker_principal_id
  ai_control_plane           = var.ai_control_plane
}
