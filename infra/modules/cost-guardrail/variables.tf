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
  description = "Percentages of the amount that alert on actual cost."
  type        = list(number)

  validation {
    condition     = alltrue([for t in var.actual_cost_thresholds : t == floor(t) && t > 0 && t <= 1000])
    error_message = "Use whole percentages from 1 to 1000."
  }
}

variable "forecast_cost_threshold" {
  description = "Percentage of the amount that alerts on forecast cost."
  type        = number

  validation {
    condition     = var.forecast_cost_threshold == floor(var.forecast_cost_threshold) && var.forecast_cost_threshold > 0 && var.forecast_cost_threshold <= 1000
    error_message = "Use a whole percentage from 1 to 1000."
  }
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
