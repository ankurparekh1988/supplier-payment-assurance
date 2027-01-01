variable "resource_group_name" {
  description = "The window's resource group, created by the bootstrap."
  type        = string
}

variable "name_prefix" {
  description = "Prefix for every resource name."
  type        = string
  default     = "spa"
}

variable "environment" {
  description = "The window environment."
  type        = string
  default     = "dev"
}

variable "image_repository" {
  description = "Repository of the imported image in the registry."
  type        = string
  default     = "supplier-payment-assurance"
}

variable "image_digest" {
  description = "Digest of the tested image (sha256:...), imported before the apps exist; null before the import."
  type        = string
  default     = null

  validation {
    condition     = var.image_digest == null || can(regex("^sha256:[0-9a-f]{64}$", var.image_digest))
    error_message = "Use the image's digest, sha256: followed by 64 hex digits; never a tag."
  }
}

variable "deploy_principal_id" {
  description = "Object ID of gh-deploy, the database's Entra administrator."
  type        = string
}

variable "deploy_principal_name" {
  description = "Display name of gh-deploy as Entra shows it."
  type        = string
}

variable "database_name" {
  description = "The application database."
  type        = string
  default     = "spa"
}

variable "queue_work" {
  description = "The work queue."
  type        = string
  default     = "spa-work"
}

variable "queue_poison" {
  description = "The poison queue."
  type        = string
  default     = "spa-poison"
}

variable "pseudonym_secret_name" {
  description = "Key Vault secret holding the pseudonym key (set by the open workflow)."
  type        = string
  default     = "spa-pseudonym-key"
}

variable "envelope_secret_name" {
  description = "Key Vault secret holding the envelope key (set by the open workflow)."
  type        = string
  default     = "spa-envelope-key"
}

variable "entra_api_client_id" {
  description = "The API registration's client ID (sign-in)."
  type        = string
}

variable "entra_spa_client_id" {
  description = "The web client's ID (sign-in)."
  type        = string
}

variable "entra_allowed_tenants" {
  description = "Comma-separated directory IDs allowed to sign in."
  type        = string
}

variable "sweep_schedule" {
  description = "Cron schedule of the maintenance sweep once active (UTC)."
  type        = string
  default     = "*/15 * * * *"
}

variable "daily_schedule" {
  description = "Cron schedule of the daily retention job once active (UTC)."
  type        = string
  default     = "30 2 * * *"
}

variable "failed_execution_metric" {
  description = "Container Apps job metric counting executions by state; as the live metric definitions name it."
  type        = string
  default     = "Executions"
}

variable "alert_email" {
  description = "Where the window's alerts go. Sensitive: plans and logs are public."
  type        = string
  sensitive   = true
}

variable "ledger" {
  description = "The bootstrap's ledger output; null until the ledger is applied and the owner sets it."
  type = object({
    table_endpoint         = string
    table_name             = string
    snapshot_container_url = string
    owner_object_id        = string
  })
  default = null
}

variable "queue_worker_role_id" {
  description = "The bootstrap's queue_worker_role_id output; null until the bootstrap has created the role."
  type        = string
  default     = null
}

variable "message_processor_retired" {
  description = "True only after the owner's queue transition (docs/deployment.md)."
  type        = bool
  default     = false
}

variable "ai_control_plane" {
  description = "True only for the owner's authorized AI control-plane deploy (docs/deployment.md)."
  type        = bool
  default     = false
}

variable "ai_mode" {
  description = "Whether the consume job may call live AI (azure) or not (fake, the default), from TERRAFORM_SETTINGS as TF_VAR_ai_mode."
  type        = string
  default     = "fake"
}

variable "agent_prompt" {
  description = "The fixed prompt every live run uses, from TERRAFORM_SETTINGS as TF_VAR_agent_prompt; the direct route by default."
  type        = string
  default     = "dup-investigate/6"
}

variable "agent_check_subject" {
  description = "The AC8 subject digest for the one-time agent-check, from TERRAFORM_SETTINGS as TF_VAR_agent_check_subject; null by default. Cleared by removing the setting."
  type        = string
  default     = null
}

variable "companies_house_secret_name" {
  description = "Key Vault secret holding the Companies House API key, for the worker job only. Null (the default) wires nothing; the secret itself is set outside Terraform."
  type        = string
  default     = null
}
