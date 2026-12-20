variable "location" {
  description = "Azure region."
  type        = string
  default     = "uksouth"
}

variable "location_short" {
  description = "Short region code used in names."
  type        = string
  default     = "uks"
}

variable "name_prefix" {
  description = "Prefix for every resource name."
  type        = string
  default     = "spa"

  validation {
    condition     = can(regex("^[a-z][a-z0-9]{1,7}$", var.name_prefix))
    error_message = "Use 2-8 lowercase letters or digits, starting with a letter."
  }
}

variable "environment" {
  description = "The window environment."
  type        = string
  default     = "dev"
}

variable "github_repository" {
  description = "GitHub repository (owner/name) whose workflows may sign in."
  type        = string
}

variable "github_owner_id" {
  description = "Numeric ID of the repository owner, for immutable OIDC subjects."
  type        = number
}

variable "github_repository_id" {
  description = "Numeric ID of the repository, for immutable OIDC subjects."
  type        = number
}

variable "operator_object_id" {
  description = "Entra object ID of the owner who applies this stack."
  type        = string
}

variable "alert_email" {
  description = "Where budget and anomaly alerts go."
  type        = string
}

variable "monthly_budget" {
  description = "Monthly budget for SPA's resource groups: the billing-currency equivalent of US$25, rounded down to the cent."
  type        = number
}

variable "state_retention_days" {
  description = "Days deleted or overwritten state can be recovered."
  type        = number
  default     = 30
}

variable "checkpoint_retention_days" {
  description = "Days a checkpoint archive and its manifest are kept from creation."
  type        = number
  default     = 35

  validation {
    condition     = var.checkpoint_retention_days == 35
    error_message = "Checkpoint retention is 35 days; the deletion proof expires with it."
  }
}

variable "tags" {
  description = "Extra tags for every resource."
  type        = map(string)
  default     = {}
}

variable "ledger_worker_principal_id" {
  description = "Object ID of the retained platform's worker identity, verified by the owner; null grants the worker no ledger rights."
  type        = string
  default     = null

  validation {
    condition     = var.ledger_worker_principal_id == null ? true : can(regex("^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", var.ledger_worker_principal_id))
    error_message = "Use the worker identity's object ID: a lowercase GUID."
  }
}

variable "ai_control_plane" {
  description = "Whether the platform may grant and remove the worker's AI data roles; the same setting creates the AI accounts in the platform."
  type        = bool
  default     = false
}
