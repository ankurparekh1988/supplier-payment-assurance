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

variable "tags" {
  description = "Extra tags for every resource."
  type        = map(string)
  default     = {}
}

variable "ledger" {
  description = "The spend ledger, from the bootstrap's ledger output; null (the default) gives the worker no ledger access or settings."
  type = object({
    table_id               = string
    table_endpoint         = string
    table_name             = string
    snapshot_container_id  = string
    snapshot_container_url = string
    owner_object_id        = string
  })
  default = null

  validation {
    condition = var.ledger == null ? true : (
      can(regex("^https://[a-z0-9]{3,24}[.]table[.]core[.]windows[.]net$", var.ledger.table_endpoint))
      && can(regex("^https://[a-z0-9]{3,24}[.]blob[.]core[.]windows[.]net/ledger-snapshots$", var.ledger.snapshot_container_url))
      && endswith(var.ledger.table_id, "/tables/${var.ledger.table_name}")
      && endswith(var.ledger.snapshot_container_id, "/containers/ledger-snapshots")
    )
    error_message = "Use the bootstrap's ledger output: an Azure table endpoint, the ledger-snapshots container and their resource IDs."
  }
}
