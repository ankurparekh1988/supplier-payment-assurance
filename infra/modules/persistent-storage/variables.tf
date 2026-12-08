variable "name" {
  description = "Storage account name: 3-24 lowercase letters and digits, globally unique."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9]{3,24}$", var.name))
    error_message = "Storage account names must be 3-24 lowercase letters or digits."
  }
}

variable "resource_group_name" {
  description = "Resource group that holds the account."
  type        = string
}

variable "location" {
  description = "Azure region."
  type        = string
}

variable "replication_type" {
  description = "Storage redundancy."
  type        = string
  default     = "LRS"
}

variable "versioning_enabled" {
  description = "Keep blob versions."
  type        = bool
  default     = true
}

variable "soft_delete_days" {
  description = "Days a deleted blob or container can be recovered."
  type        = number
  default     = 1

  validation {
    condition     = var.soft_delete_days >= 1 && var.soft_delete_days <= 365
    error_message = "Soft delete must be between 1 and 365 days."
  }
}

variable "container_names" {
  description = "Private blob containers."
  type        = list(string)
  default     = []
}

variable "table_names" {
  description = "Tables."
  type        = list(string)
  default     = []
}

variable "expiry_rules" {
  description = "Delete blobs under a prefix (container/path) this many days after creation, keyed by rule name."
  type = map(object({
    prefix = string
    days   = number
  }))
  default = {}

  validation {
    condition     = alltrue([for rule in values(var.expiry_rules) : rule.days >= 1])
    error_message = "Expiry must be at least a day."
  }
}

variable "tags" {
  description = "Tags applied to the account."
  type        = map(string)
  default     = {}
}
