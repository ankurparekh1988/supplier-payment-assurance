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

variable "window_epoch" {
  description = "This window's epoch (UUID version 7), the same on every re-run of its open."
  type        = string

  validation {
    condition     = can(regex("^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", var.window_epoch))
    error_message = "The window epoch is a lower-case UUID version 7."
  }
}

variable "expires_at" {
  description = "When the window's resources must be gone (UTC, RFC 3339): the reaper's deadline."
  type        = string

  validation {
    condition     = can(formatdate("YYYY", var.expires_at)) && endswith(var.expires_at, "Z")
    error_message = "Use an RFC 3339 UTC time, for example 2026-12-31T18:00:00Z."
  }
}

variable "activated" {
  description = "Ingress and job triggers exist only when true: set by the activation apply after OPEN."
  type        = bool
  default     = false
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

variable "job_timeout_seconds" {
  description = "Longest a job execution may run."
  type        = number
  default     = 1800
}

variable "failed_execution_metric" {
  description = "Container Apps job metric counting executions by status; confirmed on the live environment."
  type        = string
  default     = "JobExecutionCount"
}

variable "alert_email" {
  description = "Where the window's alerts go."
  type        = string
}

variable "tags" {
  description = "Extra tags for every resource."
  type        = map(string)
  default     = {}
}
