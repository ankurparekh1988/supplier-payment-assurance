# Mock providers, as in the platform stack's tests, aimed at module.platform. Nothing reaches Azure.
mock_provider "azurerm" {
  mock_data "azurerm_client_config" {
    defaults = {
      subscription_id = "00000000-0000-0000-0000-000000000001"
      tenant_id       = "00000000-0000-0000-0000-000000000002"
    }
  }
  mock_data "azurerm_resource_group" {
    defaults = {
      id       = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks"
      location = "uksouth"
    }
  }
  mock_resource "azurerm_user_assigned_identity" {
    defaults = {
      id           = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-mock"
      principal_id = "00000000-0000-0000-0000-0000000000a1"
      client_id    = "00000000-0000-0000-0000-0000000000c1"
    }
  }
  mock_resource "azurerm_storage_account" {
    defaults = {
      id                     = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.Storage/storageAccounts/stmock"
      primary_queue_endpoint = "https://stmock.queue.core.windows.net/"
    }
  }
  mock_resource "azurerm_storage_queue" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.Storage/storageAccounts/stmock/queueServices/default/queues/mock" }
  }
  mock_resource "azurerm_container_registry" {
    defaults = {
      id           = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.ContainerRegistry/registries/crmock"
      login_server = "crmock.azurecr.io"
    }
  }
  mock_resource "azurerm_key_vault" {
    defaults = {
      id        = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.KeyVault/vaults/kv-mock"
      vault_uri = "https://kv-mock.vault.azure.net/"
    }
  }
  mock_resource "azurerm_log_analytics_workspace" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.OperationalInsights/workspaces/log-mock" }
  }
  mock_resource "azurerm_postgresql_flexible_server" {
    defaults = {
      id   = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.DBforPostgreSQL/flexibleServers/psql-mock"
      fqdn = "psql-mock.postgres.database.azure.com"
    }
  }
  mock_resource "azurerm_container_app_environment" {
    defaults = {
      id = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.App/managedEnvironments/cae-mock"
    }
  }
  mock_resource "azurerm_container_app_job" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.App/jobs/caj-mock" }
  }
  mock_resource "azurerm_monitor_action_group" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.Insights/actionGroups/ag-mock" }
  }
}

# Each runtime identity its own principal and each queue its own ID, so a grant to the wrong
# identity or queue fails its assertion.
override_resource {
  target = module.platform.azurerm_user_assigned_identity.runtime["api"]
  values = {
    id           = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-spa-api"
    principal_id = "00000000-0000-0000-0000-0000000000e1"
    client_id    = "00000000-0000-0000-0000-0000000000f1"
  }
}
override_resource {
  target = module.platform.azurerm_user_assigned_identity.runtime["worker"]
  values = {
    id           = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-spa-worker"
    principal_id = "00000000-0000-0000-0000-0000000000e2"
    client_id    = "00000000-0000-0000-0000-0000000000f2"
  }
}
override_resource {
  target = module.platform.azurerm_user_assigned_identity.runtime["maintenance"]
  values = {
    id           = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-spa-maintenance"
    principal_id = "00000000-0000-0000-0000-0000000000e3"
    client_id    = "00000000-0000-0000-0000-0000000000f3"
  }
}
override_resource {
  target = module.platform.azurerm_storage_queue.this["spa-work"]
  values = { id = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.Storage/storageAccounts/stmock/queueServices/default/queues/spa-work" }
}
override_resource {
  target = module.platform.azurerm_storage_queue.this["spa-poison"]
  values = { id = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.Storage/storageAccounts/stmock/queueServices/default/queues/spa-poison" }
}
# Each AI account its own ID, so a grant on the wrong account fails its assertion.
override_resource {
  target = module.platform.azurerm_cognitive_account.ai["safety"]
  values = {
    id       = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.CognitiveServices/accounts/cs-mock"
    endpoint = "https://cs-mock.cognitiveservices.azure.com/"
  }
}
override_resource {
  target = module.platform.azurerm_cognitive_account.ai["language"]
  values = {
    id       = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.CognitiveServices/accounts/lang-mock"
    endpoint = "https://lang-mock.cognitiveservices.azure.com/"
  }
}
override_resource {
  target = module.platform.azurerm_cognitive_account.ai["openai"]
  values = {
    id       = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.CognitiveServices/accounts/oai-mock"
    endpoint = "https://oai-mock.cognitiveservices.azure.com/"
  }
}
mock_provider "random" {}

override_resource {
  target = module.platform.random_string.suffix
  values = { result = "abc123" }
}

variables {
  resource_group_name   = "rg-spa-dev-uks"
  deploy_principal_id   = "00000000-0000-0000-0000-0000000000d1"
  deploy_principal_name = "id-spa-gh-deploy"
  entra_api_client_id   = "00000000-0000-0000-0000-0000000000e1"
  entra_spa_client_id   = "00000000-0000-0000-0000-0000000000e2"
  entra_allowed_tenants = "00000000-0000-0000-0000-000000000002"
  alert_email           = "owner@example.com"
  image_digest          = "sha256:0000000000000000000000000000000000000000000000000000000000000001"
  ai_control_plane      = true
  ledger = {
    table_endpoint         = "https://stspaldgabc123.table.core.windows.net"
    table_name             = "spendledger"
    snapshot_container_url = "https://stspaldgabc123.blob.core.windows.net/ledger-snapshots"
    owner_object_id        = "00000000-0000-0000-0000-000000000003"
  }
}

# The approval travels root variable → platform module → consume job, and nowhere else.
run "approval_reaches_consume_through_the_root" {
  command = apply

  variables {
    agent_approval = {
      digests = ["2222222222222222222222222222222222222222222222222222222222222222"]
      prompt  = "dup-investigate/4"
    }
  }

  assert {
    condition = {
      for e in module.platform.job_env_names["worker"] : e => true if startswith(e, "SPA_AGENT_")
    } == { SPA_AGENT_APPROVAL = true, SPA_AGENT_PROMPT = true }
    error_message = "The approval reaches the consume job."
  }
}

run "null_removes_it" {
  command = apply

  assert {
    condition     = length([for e in module.platform.job_env_names["worker"] : e if startswith(e, "SPA_AI_") || startswith(e, "SPA_AGENT_")]) == 0
    error_message = "With the approval removed, consume has no AI or approval settings."
  }
}
