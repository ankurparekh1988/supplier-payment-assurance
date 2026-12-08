terraform {
  required_version = ">= 1.10"

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 5.8"
    }
  }
}

# Storage that outlives every window: checkpoints, their status, reference data and the
# spending ledger. Removing it is a deliberate code change, never a plan side effect.
resource "azurerm_storage_account" "this" {
  name                     = var.name
  resource_group_name      = var.resource_group_name
  location                 = var.location
  account_kind             = "StorageV2"
  account_tier             = "Standard"
  account_replication_type = var.replication_type

  # Entra ID only: no account keys or SAS.
  shared_access_key_enabled       = false
  default_to_oauth_authentication = true
  min_tls_version                 = "TLS1_2"
  https_traffic_only_enabled      = true
  allow_nested_items_to_be_public = false

  # Runners have no fixed address range; Entra ID controls access.
  public_network_access = "Enabled"

  blob_properties {
    # A proof binds a blob's version, so a replaced blob is detectable.
    versioning_enabled = var.versioning_enabled

    delete_retention_policy {
      days = var.soft_delete_days
    }

    container_delete_retention_policy {
      days = var.soft_delete_days
    }
  }

  tags = var.tags

  lifecycle {
    prevent_destroy = true
  }
}

resource "azurerm_storage_container" "this" {
  for_each = toset(var.container_names)

  name                  = each.value
  storage_account_id    = azurerm_storage_account.this.id
  container_access_type = "private"

  lifecycle {
    prevent_destroy = true
  }
}

resource "azurerm_storage_table" "this" {
  for_each = toset(var.table_names)

  name               = each.value
  storage_account_id = azurerm_storage_account.this.id

  lifecycle {
    prevent_destroy = true
  }
}

# Retention by age since creation, per container prefix: never extended by a later read or
# write. Previous versions go with the current one.
resource "azurerm_storage_management_policy" "this" {
  count = length(var.expiry_rules) > 0 ? 1 : 0

  storage_account_id = azurerm_storage_account.this.id

  dynamic "rule" {
    for_each = var.expiry_rules
    content {
      name    = rule.key
      enabled = true

      filters {
        blob_types   = ["blockBlob"]
        prefix_match = [rule.value.prefix]
      }

      actions {
        base_blob {
          delete_after_days_since_creation_greater_than = rule.value.days
        }
        version {
          delete_after_days_since_creation = rule.value.days
        }
      }
    }
  }
}

resource "azurerm_management_lock" "this" {
  name       = "protect-${var.name}"
  scope      = azurerm_storage_account.this.id
  lock_level = "CanNotDelete"
  notes      = "Outlives every window. Remove this lock deliberately before deleting the account."
}
