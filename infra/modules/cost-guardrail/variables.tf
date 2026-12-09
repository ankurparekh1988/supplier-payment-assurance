variable "budget_name" {
  description = "Name of the budget."
  type        = string
}

variable "action_group_name" {
  description = "Name of the alert action group."
  type        = string
}

variable "action_group_short_name" {
  description = "Short name shown in alert messages (at most 12 characters)."
  type        = string
}

variable "resource_group_name" {
  description = "Resource group holding the action group."
  type        = string
}

variable "scope_id" {
  description = "Subscription the budget covers (/subscriptions/<id>)."
  type        = string

  validation {
    condition     = can(regex("^/subscriptions/[0-9a-f-]{36}$", var.scope_id))
    error_message = "Use the subscription's resource ID."
  }
}

variable "resource_group_names" {
  description = "Resource groups the budget counts; empty counts the whole subscription."
  type        = list(string)
  default     = []
}

variable "monthly_amount" {
  description = "Monthly budget, in the billing currency."
  type        = number

  validation {
    condition     = var.monthly_amount > 0
    error_message = "The budget must be positive."
  }
}

variable "actual_cost_thresholds" {
  description = "Percentages of actual cost that alert."
  type        = list(number)
  default     = [50, 80, 100]
}

variable "alert_email" {
  description = "Where alerts go."
  type        = string

  validation {
    condition     = can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", var.alert_email))
    error_message = "Use an email address."
  }
}

variable "tags" {
  description = "Tags for the action group."
  type        = map(string)
  default     = {}
}
