module "platform" {
  source = "../../stacks/platform"

  resource_group_name       = var.resource_group_name
  name_prefix               = var.name_prefix
  environment               = var.environment
  image_repository          = var.image_repository
  image_digest              = var.image_digest
  deploy_principal_id       = var.deploy_principal_id
  deploy_principal_name     = var.deploy_principal_name
  database_name             = var.database_name
  queue_work                = var.queue_work
  queue_poison              = var.queue_poison
  pseudonym_secret_name     = var.pseudonym_secret_name
  envelope_secret_name      = var.envelope_secret_name
  entra_api_client_id       = var.entra_api_client_id
  entra_spa_client_id       = var.entra_spa_client_id
  entra_allowed_tenants     = var.entra_allowed_tenants
  sweep_schedule            = var.sweep_schedule
  daily_schedule            = var.daily_schedule
  failed_execution_metric   = var.failed_execution_metric
  alert_email               = var.alert_email
  ledger                    = var.ledger
  queue_worker_role_id      = var.queue_worker_role_id
  message_processor_retired = var.message_processor_retired
  ai_control_plane          = var.ai_control_plane
  ai_mode                   = var.ai_mode
  agent_prompt              = var.agent_prompt
  agent_check_subject       = var.agent_check_subject

  companies_house_secret_name = var.companies_house_secret_name
}
