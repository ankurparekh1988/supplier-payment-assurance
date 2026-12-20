terraform {
  required_version = ">= 1.10"

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 5.8"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.9"
    }
  }
}

data "azurerm_client_config" "current" {}

# The window's group is the bootstrap's and outlives every window; this stack only fills it.
data "azurerm_resource_group" "window" {
  name = var.resource_group_name
}

locals {
  location = data.azurerm_resource_group.window.location

  tags = merge(var.tags, {
    project     = var.name_prefix
    environment = var.environment
    managed-by  = "terraform"
  })

  # Each runtime process is its own managed identity and its own database login.
  runtime = {
    api         = { role = "spa_app" }
    worker      = { role = "spa_worker" }
    maintenance = { role = "spa_dispatcher" }
  }
}

resource "random_string" "suffix" {
  length  = 6
  upper   = false
  special = false
}

resource "azurerm_user_assigned_identity" "runtime" {
  for_each = local.runtime

  name                = "id-${var.name_prefix}-${each.key}"
  resource_group_name = data.azurerm_resource_group.window.name
  location            = local.location
  tags                = local.tags
}

# --- Window queues ------------------------------------------------------------------------------

# Disposable: rebuilt every window. Entra ID only; no versioning, a day's soft delete.
# tflint-ignore: azurerm_resources_missing_prevent_destroy
resource "azurerm_storage_account" "window" {
  name                     = substr("st${var.name_prefix}win${random_string.suffix.result}", 0, 24)
  resource_group_name      = data.azurerm_resource_group.window.name
  location                 = local.location
  account_kind             = "StorageV2"
  account_tier             = "Standard"
  account_replication_type = "LRS"

  shared_access_key_enabled       = false
  default_to_oauth_authentication = true
  min_tls_version                 = "TLS1_2"
  https_traffic_only_enabled      = true
  allow_nested_items_to_be_public = false
  public_network_access           = "Enabled"

  blob_properties {
    delete_retention_policy {
      days = 1
    }
  }

  tags = local.tags
}

resource "azurerm_storage_queue" "this" {
  for_each = toset([var.queue_work, var.queue_poison])

  name               = each.value
  storage_account_id = azurerm_storage_account.window.id
}

locals {
  # Message Processor stays at its address until the owner's transition has removed it, so no
  # deploy replaces or deletes it.
  legacy_processor = var.message_processor_retired ? {} : {
    worker-process-work = { identity = "worker", queue = var.queue_work, role = "Storage Queue Data Message Processor" }
  }
  queue_grants = merge(local.legacy_processor, {
    api-send-work        = { identity = "api", queue = var.queue_work, role = "Storage Queue Data Message Sender" }
    worker-send-poison   = { identity = "worker", queue = var.queue_poison, role = "Storage Queue Data Message Sender" }
    dispatch-send-work   = { identity = "maintenance", queue = var.queue_work, role = "Storage Queue Data Message Sender" }
    dispatch-send-poison = { identity = "maintenance", queue = var.queue_poison, role = "Storage Queue Data Message Sender" }
  })
}

# Per queue, per identity: the allow and deny are proven per identity in the window (A2).
resource "azurerm_role_assignment" "queue" {
  for_each = local.queue_grants

  scope                = azurerm_storage_queue.this[each.value.queue].id
  role_definition_name = each.value.role
  principal_id         = azurerm_user_assigned_identity.runtime[each.value.identity].principal_id
  principal_type       = "ServicePrincipal"
}

# The worker's scoped role on the work queue, added beside the old grants once the bootstrap has
# created it; the owner's transition then removes those (docs/deployment.md).
resource "azurerm_role_assignment" "worker_queue" {
  count = var.queue_worker_role_id == null ? 0 : 1

  scope              = azurerm_storage_queue.this[var.queue_work].id
  role_definition_id = var.queue_worker_role_id
  principal_id       = azurerm_user_assigned_identity.runtime["worker"].principal_id
  principal_type     = "ServicePrincipal"
}

# --- Images and secrets -------------------------------------------------------------------------

# The exact tested image is imported by digest, never built here.
# tflint-ignore: azurerm_resources_missing_prevent_destroy
resource "azurerm_container_registry" "this" {
  name                = substr("cr${var.name_prefix}${random_string.suffix.result}", 0, 50)
  resource_group_name = data.azurerm_resource_group.window.name
  location            = local.location
  sku                 = "Basic"
  admin_enabled       = false
  tags                = local.tags
}

resource "azurerm_role_assignment" "acr_pull" {
  for_each = local.runtime

  scope                = azurerm_container_registry.this.id
  role_definition_name = "AcrPull"
  principal_id         = azurerm_user_assigned_identity.runtime[each.key].principal_id
  principal_type       = "ServicePrincipal"
}

# The keys are set by the open workflow from environment secrets and granted per secret, so
# their values never reach Terraform state.
# tflint-ignore: azurerm_resources_missing_prevent_destroy
resource "azurerm_key_vault" "this" {
  name                       = substr("kv-${var.name_prefix}-${random_string.suffix.result}", 0, 24)
  resource_group_name        = data.azurerm_resource_group.window.name
  location                   = local.location
  tenant_id                  = data.azurerm_client_config.current.tenant_id
  sku_name                   = "standard"
  rbac_authorization_enabled = true
  purge_protection_enabled   = false
  soft_delete_retention_days = 7
  tags                       = local.tags
}

# The open workflow sets the keys; nothing else may write them.
resource "azurerm_role_assignment" "deploy_secrets" {
  scope                = azurerm_key_vault.this.id
  role_definition_name = "Key Vault Secrets Officer"
  principal_id         = var.deploy_principal_id
  principal_type       = "ServicePrincipal"
}

# --- Monitoring ---------------------------------------------------------------------------------

resource "azurerm_log_analytics_workspace" "this" {
  name                = "log-${var.name_prefix}-${var.environment}"
  resource_group_name = data.azurerm_resource_group.window.name
  location            = local.location
  sku                 = "PerGB2018"
  retention_in_days   = 30
  daily_quota_gb      = 0.1
  tags                = local.tags
}

