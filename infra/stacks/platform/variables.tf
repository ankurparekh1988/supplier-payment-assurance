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

variable "companies_house_secret_name" {
  description = "Key Vault secret holding the Companies House API key for on-demand screening, given to the worker job only as COMPANIES_HOUSE_API_KEY. Null (the default) wires nothing."
  type        = string
  default     = null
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
  description = "The spend ledger's settings, from the bootstrap's ledger output; null (the default) gives the worker's jobs none."
  type = object({
    table_endpoint         = string
    table_name             = string
    snapshot_container_url = string
    owner_object_id        = string
  })
  default = null

  validation {
    condition = var.ledger == null ? true : (
      can(regex("^https://[a-z0-9]{3,24}[.]table[.]core[.]windows[.]net$", var.ledger.table_endpoint))
      && can(regex("^https://[a-z0-9]{3,24}[.]blob[.]core[.]windows[.]net/ledger-snapshots$", var.ledger.snapshot_container_url))
      && var.ledger.table_name == "spendledger"
    )
    error_message = "Use the bootstrap's ledger output: an Azure table endpoint, the spendledger table and the ledger-snapshots container."
  }
}

variable "queue_worker_role_id" {
  description = "The bootstrap's queue_worker_role_id output; null (the default) until the bootstrap has created the role."
  type        = string
  default     = null

  validation {
    condition     = var.queue_worker_role_id == null ? true : can(regex("^/subscriptions/[0-9a-f-]{36}(/resourceGroups/[^/]+)?/providers/Microsoft[.]Authorization/roleDefinitions/[0-9a-f-]{36}$", var.queue_worker_role_id))
    error_message = "Use the bootstrap's queue_worker_role_id output: a role definition resource ID."
  }
}

variable "message_processor_retired" {
  description = "Set only once the owner's transition has removed the worker's Message Processor assignment (docs/deployment.md)."
  type        = bool
  default     = false

  validation {
    condition     = !var.message_processor_retired || var.queue_worker_role_id != null
    error_message = "Message Processor is retired only after the queue worker role is granted."
  }
}

variable "ai_control_plane" {
  description = "Create the AI accounts, the pinned deployments and the worker's grants; the bootstrap's setting of the same name must allow those grants first."
  type        = bool
  default     = false
}

variable "ai_mode" {
  description = "Whether the consume job may call live AI: \"azure\", or \"fake\" (the default). Set once; the spend ledger's enable and disable then turn live runs on and off without a deploy."
  type        = string
  default     = "fake"
  nullable    = false

  validation {
    condition     = contains(["fake", "azure"], var.ai_mode)
    error_message = "ai_mode is fake or azure."
  }
}

variable "agent_prompt" {
  description = "The fixed prompt every live run uses: the direct route, or the A5 route with its one lookup."
  type        = string
  default     = "dup-investigate/6"
  nullable    = false

  validation {
    condition     = contains(["dup-investigate/6", "dup-investigate-a5/6"], var.agent_prompt)
    error_message = "agent_prompt is one of the two fixed prompts."
  }
}

variable "agent_check_subject" {
  description = "The owner's AC8 subject digest for the one-time agent-check; null (the default) makes the job refuse. Cleared by removing the setting."
  type        = string
  default     = null

  validation {
    condition     = var.agent_check_subject == null ? true : can(regex("^[0-9a-f]{64}$", var.agent_check_subject))
    error_message = "agent_check_subject is a 64 lower-case hex digest."
  }
}
