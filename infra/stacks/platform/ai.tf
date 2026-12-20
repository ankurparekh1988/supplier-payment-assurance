# --- AI control plane (off unless the owner approves it) --------------------------------------

locals {
  # Approved together: a different model, version, SKU or rate is a reviewed change, never a
  # setting. Global Standard may process prompts outside the UK, so only generated data is sent.
  chat_model      = { name = "gpt-5.4-mini", version = "2026-03-17", sku = "GlobalStandard", capacity = 10 }
  embedding_model = { name = "text-embedding-3-large", version = "1", sku = "Standard", capacity = 10 }

  # F0 quota is a hard stop with no overage; the worker is the only principal with data rights.
  ai_accounts = var.ai_control_plane ? {
    safety   = { prefix = "cs", kind = "ContentSafety", sku = "F0", role = "Cognitive Services User" }
    language = { prefix = "lang", kind = "TextAnalytics", sku = "F0", role = "Cognitive Services User" }
    openai   = { prefix = "oai", kind = "OpenAI", sku = "S0", role = "Cognitive Services OpenAI User" }
  } : {}
}

# Entra only: with local auth off there are no usable keys, and the provider doesn't read them.
# tflint-ignore: azurerm_resources_missing_prevent_destroy
resource "azurerm_cognitive_account" "ai" {
  for_each = local.ai_accounts

  name                          = "${each.value.prefix}-${var.name_prefix}-${random_string.suffix.result}"
  resource_group_name           = data.azurerm_resource_group.window.name
  location                      = local.location
  kind                          = each.value.kind
  sku_name                      = each.value.sku
  custom_subdomain_name         = "${each.value.prefix}-${var.name_prefix}-${random_string.suffix.result}"
  local_auth_enabled            = false
  public_network_access_enabled = true

  identity {
    type = "SystemAssigned"
  }

  tags = local.tags
}

resource "azurerm_cognitive_deployment" "chat" {
  count = var.ai_control_plane ? 1 : 0

  name                   = "chat"
  cognitive_account_id   = azurerm_cognitive_account.ai["openai"].id
  version_upgrade_option = "NoAutoUpgrade"

  model {
    format  = "OpenAI"
    name    = local.chat_model.name
    version = local.chat_model.version
  }

  sku {
    name     = local.chat_model.sku
    capacity = local.chat_model.capacity
  }
}

# After the chat deployment: Azure refuses a second deployment change on an account mid-change.
resource "azurerm_cognitive_deployment" "embeddings" {
  count = var.ai_control_plane ? 1 : 0

  name                   = "embeddings"
  cognitive_account_id   = azurerm_cognitive_account.ai["openai"].id
  version_upgrade_option = "NoAutoUpgrade"

  model {
    format  = "OpenAI"
    name    = local.embedding_model.name
    version = local.embedding_model.version
  }

  sku {
    name     = local.embedding_model.sku
    capacity = local.embedding_model.capacity
  }

  depends_on = [azurerm_cognitive_deployment.chat]
}

# One account-scoped data role each, to the worker only; OpenAI User is inference only.
resource "azurerm_role_assignment" "worker_ai" {
  for_each = local.ai_accounts

  scope                = azurerm_cognitive_account.ai[each.key].id
  role_definition_name = each.value.role
  principal_id         = azurerm_user_assigned_identity.runtime["worker"].principal_id
  principal_type       = "ServicePrincipal"
}
