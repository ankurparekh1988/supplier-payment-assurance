# The window platform with mock providers: what exists before and after activation, the
# database's settings and each identity's wiring. Nothing reaches Azure.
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
  target = azurerm_user_assigned_identity.runtime["api"]
  values = {
    id           = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-spa-api"
    principal_id = "00000000-0000-0000-0000-0000000000e1"
    client_id    = "00000000-0000-0000-0000-0000000000f1"
  }
}
override_resource {
  target = azurerm_user_assigned_identity.runtime["worker"]
  values = {
    id           = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-spa-worker"
    principal_id = "00000000-0000-0000-0000-0000000000e2"
    client_id    = "00000000-0000-0000-0000-0000000000f2"
  }
}
override_resource {
  target = azurerm_user_assigned_identity.runtime["maintenance"]
  values = {
    id           = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-spa-maintenance"
    principal_id = "00000000-0000-0000-0000-0000000000e3"
    client_id    = "00000000-0000-0000-0000-0000000000f3"
  }
}
override_resource {
  target = azurerm_storage_queue.this["spa-work"]
  values = { id = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.Storage/storageAccounts/stmock/queueServices/default/queues/spa-work" }
}
override_resource {
  target = azurerm_storage_queue.this["spa-poison"]
  values = { id = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.Storage/storageAccounts/stmock/queueServices/default/queues/spa-poison" }
}
# Each AI account its own ID, so a grant on the wrong account fails its assertion.
override_resource {
  target = azurerm_cognitive_account.ai["safety"]
  values = {
    id       = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.CognitiveServices/accounts/cs-mock"
    endpoint = "https://cs-mock.cognitiveservices.azure.com/"
  }
}
override_resource {
  target = azurerm_cognitive_account.ai["language"]
  values = {
    id       = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.CognitiveServices/accounts/lang-mock"
    endpoint = "https://lang-mock.cognitiveservices.azure.com/"
  }
}
override_resource {
  target = azurerm_cognitive_account.ai["openai"]
  values = {
    id       = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-dev-uks/providers/Microsoft.CognitiveServices/accounts/oai-mock"
    endpoint = "https://oai-mock.cognitiveservices.azure.com/"
  }
}
mock_provider "random" {}

override_resource {
  target = random_string.suffix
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
}

run "before_the_image" {
  command = apply

  assert {
    condition     = length(azurerm_container_app.api) == 0 && length(azurerm_container_app_job.this) == 0
    error_message = "No app or job exists before the tested image is imported."
  }

  assert {
    condition = (
      # Azure gives every new environment its built-in Consumption profile; declared, so no drift.
      [for p in azurerm_container_app_environment.this.workload_profile : p.workload_profile_type] == ["Consumption"]
      && try(length(azurerm_container_app_environment.this.infrastructure_subnet_id), 0) == 0
    )
    error_message = "The environment is Consumption-only."
  }

  assert {
    condition = (
      azurerm_postgresql_flexible_server.this.version == "16"
      && azurerm_postgresql_flexible_server.this.sku_name == "B_Standard_B1ms"
      && azurerm_postgresql_flexible_server.this.storage_mb == 32768
      && azurerm_postgresql_flexible_server.this.auto_grow_enabled == false
      && azurerm_postgresql_flexible_server.this.backup_retention_days == 7
      && azurerm_postgresql_flexible_server.this.authentication[0].password_auth_enabled == false
      && azurerm_postgresql_flexible_server.this.authentication[0].active_directory_auth_enabled == true
    )
    error_message = "PostgreSQL 16 B1ms, 32 GiB, no auto-grow, 7-day backups, Entra-only."
  }

  assert {
    # Runners don't reliably count as Azure services, so the network is open; Entra is the gate.
    condition = (
      azurerm_postgresql_flexible_server_firewall_rule.runners.start_ip_address == "0.0.0.0"
      && azurerm_postgresql_flexible_server_firewall_rule.runners.end_ip_address == "255.255.255.255"
      && azurerm_postgresql_flexible_server_firewall_rule.runners.server_id == azurerm_postgresql_flexible_server.this.id
      && azurerm_postgresql_flexible_server.this.authentication[0].password_auth_enabled == false
    )
    error_message = "Any address may reach the window's server only because every login needs an Entra token."
  }

  assert {
    condition = (
      azurerm_postgresql_flexible_server_active_directory_administrator.deploy.object_id == var.deploy_principal_id
      && azurerm_postgresql_flexible_server_active_directory_administrator.deploy.principal_type == "ServicePrincipal"
    )
    error_message = "The database's Entra administrator is gh-deploy."
  }

  assert {
    condition = alltrue([
      for tags in [azurerm_postgresql_flexible_server.this.tags, azurerm_container_registry.this.tags, azurerm_key_vault.this.tags] :
      tags["project"] == "spa" && !contains(keys(tags), "window_epoch") && !contains(keys(tags), "expires_at")
    ])
    error_message = "Resources carry the project tags, and no window epoch or expiry."
  }

  assert {
    condition = (
      azurerm_storage_account.window.shared_access_key_enabled == false
      && azurerm_container_registry.this.admin_enabled == false
      && azurerm_key_vault.this.rbac_authorization_enabled == true
    )
    error_message = "No keys, admin users or local auth: Entra everywhere."
  }

  assert {
    # The provider refuses a workspace without this, but only at apply: mocks don't see it.
    condition     = azurerm_container_app_environment.this.logs_destination == "log-analytics"
    error_message = "The Container Apps environment sends its logs to the window's workspace."
  }

  assert {
    condition = (
      output.hosted_target.port == 5432
      && output.hosted_target.database == "spa"
      && output.hosted_target.fqdn == "psql-mock.postgres.database.azure.com"
    )
    error_message = "The deployment outputs name the approved server and database."
  }

  assert {
    condition     = output.runtime_principals == { spa_app = "00000000-0000-0000-0000-0000000000e1", spa_worker = "00000000-0000-0000-0000-0000000000e2", spa_dispatcher = "00000000-0000-0000-0000-0000000000e3" }
    error_message = "Each runtime identity maps to exactly its own database role."
  }
}

run "imported" {
  command = apply

  variables {
    image_digest = "sha256:0000000000000000000000000000000000000000000000000000000000000001"
  }

  assert {
    condition     = length(azurerm_container_app.api[0].ingress) == 1 && azurerm_container_app.api[0].template[0].min_replicas == 0 && azurerm_container_app.api[0].template[0].max_replicas == 1
    error_message = "The API has its ingress from creation; it scales to zero, one replica at most."
  }

  assert {
    condition = (
      length(azurerm_container_app_job.this["worker"].event_trigger_config) == 1
      && length(azurerm_container_app_job.this["maintenance"].schedule_trigger_config) == 1
      && length(azurerm_container_app_job.this["daily"].schedule_trigger_config) == 1
      && length(azurerm_container_app_job.this["startup"].manual_trigger_config) == 1
    )
    error_message = "Every job has its real trigger from creation: activation never replaces one."
  }

  assert {
    condition     = azurerm_container_app.api[0].template[0].container[0].image == "crmock.azurecr.io/supplier-payment-assurance@sha256:0000000000000000000000000000000000000000000000000000000000000001"
    error_message = "The app runs exactly the imported digest."
  }

  assert {
    condition = (
      [for e in azurerm_container_app.api[0].template[0].container[0].env : e.value if e.name == "SPA_DATABASE_URL"][0] == "postgresql+asyncpg://spa_app@psql-mock.postgres.database.azure.com:5432/spa"
      && [for e in azurerm_container_app_job.this["maintenance"].template[0].container[0].env : e.value if e.name == "SPA_DATABASE_URL"][0] == "postgresql+asyncpg://spa_dispatcher@psql-mock.postgres.database.azure.com:5432/spa"
      && [for e in azurerm_container_app_job.this["worker"].template[0].container[0].env : e.value if e.name == "SPA_DATABASE_URL"][0] == "postgresql+asyncpg://spa_worker@psql-mock.postgres.database.azure.com:5432/spa"
    )
    error_message = "Each process connects as its own role, with no password in its URL."
  }

  assert {
    condition = alltrue([
      for job in azurerm_container_app_job.this :
      [for e in job.template[0].container[0].env : e.value if e.name == "SPA_DATABASE_AUTH"][0] == "entra-mi"
      && [for e in job.template[0].container[0].env : e.value if e.name == "SPA_WINDOW_STATE"][0] == "database"
    ])
    error_message = "Jobs sign in with their managed identity and are admitted by the window state."
  }
}

run "fixed_startup_and_probes" {
  command = apply

  variables {
    image_digest = "sha256:0000000000000000000000000000000000000000000000000000000000000001"
  }

  assert {
    condition = (
      jsonencode(azurerm_container_app_job.this["startup"].template[0].container[0].command) == jsonencode(["python", "-m", "spa.jobs", "dispatch", "--startup"])
      && length(azurerm_container_app_job.this["startup"].manual_trigger_config) == 1
    )
    error_message = "The startup sweep is a fixed command and always manual."
  }

  assert {
    condition = (
      toset(keys(azurerm_container_app_job.probe)) == toset(["api", "worker", "maintenance"])
      && [for e in azurerm_container_app_job.probe["api"].template[0].container[0].env : e.value if e.name == "SPA_DATABASE_URL"][0] == "postgresql+asyncpg://spa_app@psql-mock.postgres.database.azure.com:5432/spa"
      && [for e in azurerm_container_app_job.probe["maintenance"].template[0].container[0].env : e.value if e.name == "SPA_DATABASE_URL"][0] == "postgresql+asyncpg://spa_dispatcher@psql-mock.postgres.database.azure.com:5432/spa"
      && alltrue([for name, job in azurerm_container_app_job.probe : length(job.identity[0].identity_ids) == 1])
    )
    error_message = "One probe per runtime identity, each with only its own identity and role."
  }
}

run "deployed" {
  command = apply

  variables {
    image_digest = "sha256:0000000000000000000000000000000000000000000000000000000000000001"
  }

  assert {
    condition     = output.api_url == "https://${azurerm_container_app.api[0].ingress[0].fqdn}"
    error_message = "The deployment outputs the API's URL, for the smoke test."
  }

  assert {
    condition = (
      length(azurerm_container_app_job.this["worker"].event_trigger_config) == 1
      && azurerm_container_app_job.this["worker"].event_trigger_config[0].scale[0].rules[0].identity_id != null
      && length(azurerm_container_app_job.this["maintenance"].schedule_trigger_config) == 1
      && length(azurerm_container_app_job.this["daily"].schedule_trigger_config) == 1
    )
    error_message = "The worker has its queue trigger (managed identity, no keys); the others their schedules."
  }

  assert {
    condition     = length(azurerm_monitor_metric_alert.failed_sweep) == 1
    error_message = "A failed sweep pages the owner."
  }

  assert {
    # As the live Microsoft.App/jobs metric definitions name them; Azure refuses any other name.
    condition = (
      azurerm_monitor_metric_alert.failed_sweep[0].criteria[0].metric_name == "Executions"
      && azurerm_monitor_metric_alert.failed_sweep[0].criteria[0].dimension[0].name == "state"
      && azurerm_monitor_metric_alert.failed_sweep[0].criteria[0].dimension[0].values == tolist(["Failed"])
    )
    error_message = "The alert counts the jobs' Executions metric split by its state dimension."
  }
}

run "queue_rights" {
  command = apply

  assert {
    condition = (
      [for name, g in local.queue_grants : g.queue if g.identity == "api"] == [var.queue_work]
      && [for name, g in local.queue_grants : g.role if g.identity == "api"] == ["Storage Queue Data Message Sender"]
    )
    error_message = "The API only sends to the work queue; it never touches the poison queue."
  }
}

run "a_tag_is_never_an_image" {
  command = plan

  variables {
    image_digest = "latest"
  }

  expect_failures = [var.image_digest]
}

run "bounded_jobs" {
  command = apply

  variables {
    image_digest = "sha256:0000000000000000000000000000000000000000000000000000000000000001"
  }

  assert {
    condition = (
      azurerm_container_app_job.this["maintenance"].replica_timeout_in_seconds == 120
      && alltrue([for name in ["worker", "daily", "startup"] : azurerm_container_app_job.this[name].replica_timeout_in_seconds == 300])
      && alltrue([for name, job in azurerm_container_app_job.probe : job.replica_timeout_in_seconds == 120])
      && alltrue([for name, job in merge(azurerm_container_app_job.this, azurerm_container_app_job.probe) : job.replica_retry_limit == 0])
    )
    error_message = "The sweep runs at most 120 s, the other jobs 300 s and the probes 120 s, never retried."
  }

  assert {
    condition     = jsonencode(azurerm_container_app_job.this["worker"].template[0].container[0].command) == jsonencode(["python", "-m", "spa.jobs", "consume", "--drain"])
    error_message = "Each worker execution drains the queue and exits."
  }

  assert {
    # The worker may peek but not read the queue's properties; peek-counting needs only that.
    condition = (
      azurerm_container_app_job.this["worker"].event_trigger_config[0].scale[0].rules[0].metadata["queueLengthStrategy"] == "visibleonly"
    )
    error_message = "The worker's trigger counts visible messages by peeking."
  }
}

run "campaign_job" {
  command = apply

  variables {
    image_digest = "sha256:0000000000000000000000000000000000000000000000000000000000000001"
  }

  assert {
    condition = (
      jsonencode(azurerm_container_app_job.this["campaign"].template[0].container[0].command) == jsonencode(["python", "-m", "spa.jobs", "campaign"])
      && length(azurerm_container_app_job.this["campaign"].manual_trigger_config) == 1
      && azurerm_container_app_job.this["campaign"].replica_timeout_in_seconds == 3600
      && [for e in azurerm_container_app_job.this["campaign"].template[0].container[0].env : e.value if e.name == "SPA_DATABASE_URL"][0] == "postgresql+asyncpg://spa_worker@psql-mock.postgres.database.azure.com:5432/spa"
    )
    error_message = "The hosted run is a fixed command, started by hand, as the worker, within an hour."
  }
}

run "queue_grants_bind_identity_queue_and_role" {
  command = apply

  assert {
    condition = (
      length(distinct([for i in azurerm_user_assigned_identity.runtime : i.principal_id])) == 3
      && azurerm_storage_queue.this[var.queue_work].id != azurerm_storage_queue.this[var.queue_poison].id
    )
    error_message = "Fixture: every runtime identity and both queues are distinguishable."
  }

  assert {
    condition = alltrue([
      for name, g in local.queue_grants : (
        azurerm_role_assignment.queue[name].principal_id == azurerm_user_assigned_identity.runtime[g.identity].principal_id
        && azurerm_role_assignment.queue[name].scope == azurerm_storage_queue.this[g.queue].id
        && azurerm_role_assignment.queue[name].role_definition_name == g.role
        && azurerm_role_assignment.queue[name].principal_type == "ServicePrincipal"
      )
    ])
    error_message = "Each queue grant goes to its own identity, at its own queue, with its own role."
  }
}

# Before the bootstrap change: exactly what the retained platform has, so a deploy changes nothing.
run "queue_before_the_change" {
  command = apply

  assert {
    condition = (
      { for name, g in local.queue_grants : name => [g.queue, g.role] if g.identity == "worker" } == {
        worker-process-work = [var.queue_work, "Storage Queue Data Message Processor"]
        worker-send-poison  = [var.queue_poison, "Storage Queue Data Message Sender"]
      }
      && length(azurerm_role_assignment.worker_queue) == 0
    )
    error_message = "Until the role exists the worker keeps Message Processor at the same address, and nothing is added."
  }
}

# Staged: the scoped role is added beside Message Processor, at a new address.
run "queue_role_staged" {
  command = apply

  variables {
    queue_worker_role_id = "/subscriptions/00000000-0000-0000-0000-000000000001/providers/Microsoft.Authorization/roleDefinitions/6b1f5a52-1c87-5a3f-9b77-1d5a9b4b2f11"
  }

  assert {
    condition = (
      azurerm_role_assignment.worker_queue[0].principal_id == azurerm_user_assigned_identity.runtime["worker"].principal_id
      && azurerm_role_assignment.worker_queue[0].scope == azurerm_storage_queue.this[var.queue_work].id
      && azurerm_role_assignment.worker_queue[0].role_definition_id == var.queue_worker_role_id
      && azurerm_role_assignment.worker_queue[0].principal_type == "ServicePrincipal"
    )
    error_message = "The worker, and only the worker, gets the queue worker role on the work queue only."
  }

  assert {
    condition     = azurerm_role_assignment.queue["worker-process-work"].role_definition_name == "Storage Queue Data Message Processor"
    error_message = "Message Processor stays until the owner's transition removes it."
  }
}

# Final: after the owner's transition the worker has the scoped role and its poison sender only.
run "queue_role_final" {
  command = apply

  variables {
    queue_worker_role_id      = "/subscriptions/00000000-0000-0000-0000-000000000001/providers/Microsoft.Authorization/roleDefinitions/6b1f5a52-1c87-5a3f-9b77-1d5a9b4b2f11"
    message_processor_retired = true
  }

  assert {
    condition = (
      { for name, g in local.queue_grants : name => [g.queue, g.role] if g.identity == "worker" } == {
        worker-send-poison = [var.queue_poison, "Storage Queue Data Message Sender"]
      }
      && azurerm_role_assignment.worker_queue[0].scope == azurerm_storage_queue.this[var.queue_work].id
      && !contains([for g in values(local.queue_grants) : g.role], "Storage Queue Data Message Processor")
    )
    error_message = "After the transition the worker's work-queue right is the scoped role alone; it still sends to poison."
  }
}

run "message_processor_is_not_retired_before_the_role" {
  command = plan

  variables {
    message_processor_retired = true
  }

  expect_failures = [var.message_processor_retired]
}

run "no_ledger_by_default" {
  command = apply

  variables {
    image_digest = "sha256:0000000000000000000000000000000000000000000000000000000000000001"
  }

  assert {
    condition = alltrue([
      for job in azurerm_container_app_job.this :
      !contains([for e in job.template[0].container[0].env : e.name], "SPA_LEDGER_TABLE_ENDPOINT")
    ])
    error_message = "Without the ledger variable no job has ledger settings."
  }
}

run "ledger_for_the_worker_jobs_but_agent_check" {
  command = apply

  variables {
    image_digest = "sha256:0000000000000000000000000000000000000000000000000000000000000001"
    ledger = {
      table_endpoint         = "https://stspaldgabc123.table.core.windows.net"
      table_name             = "spendledger"
      snapshot_container_url = "https://stspaldgabc123.blob.core.windows.net/ledger-snapshots"
      owner_object_id        = "00000000-0000-0000-0000-000000000003"
    }
  }

  assert {
    condition = {
      for name, job in azurerm_container_app_job.this :
      name => contains([for e in job.template[0].container[0].env : e.name], "SPA_LEDGER_TABLE_ENDPOINT")
      } == {
      worker        = true
      daily         = true
      campaign      = true
      maintenance   = false
      startup       = false
      "agent-check" = false
    }
    error_message = "Consume, daily and campaign carry the ledger; maintenance, startup and agent-check never do."
  }
}

run "a_ledger_outside_azure_storage_is_refused" {
  command = plan

  variables {
    ledger = {
      table_endpoint         = "http://127.0.0.1:10002"
      table_name             = "spendledger"
      snapshot_container_url = "https://stspaldgabc123.blob.core.windows.net/ledger-snapshots"
      owner_object_id        = "00000000-0000-0000-0000-000000000003"
    }
  }

  expect_failures = [var.ledger]
}

run "no_ai_by_default" {
  command = apply

  variables {
    image_digest = "sha256:0000000000000000000000000000000000000000000000000000000000000001"
  }

  assert {
    condition = (
      length(azurerm_cognitive_account.ai) == 0
      && length(azurerm_cognitive_deployment.chat) == 0
      && length(azurerm_cognitive_deployment.embeddings) == 0
      && length(azurerm_role_assignment.worker_ai) == 0
      && output.ai == null
    )
    error_message = "Without the AI control plane nothing AI is planned."
  }
}

run "ai_control_plane" {
  command = apply

  variables {
    image_digest     = "sha256:0000000000000000000000000000000000000000000000000000000000000001"
    ai_control_plane = true
  }

  assert {
    condition = (
      { for k, a in azurerm_cognitive_account.ai : k => [a.kind, a.sku_name, a.location] } == {
        safety   = ["ContentSafety", "F0", "uksouth"]
        language = ["TextAnalytics", "F0", "uksouth"]
        openai   = ["OpenAI", "S0", "uksouth"]
      }
    )
    error_message = "Exactly the two F0 accounts and one OpenAI S0 account, all in UK South."
  }

  assert {
    condition = alltrue([
      for a in azurerm_cognitive_account.ai : (
        a.local_auth_enabled == false
        && a.custom_subdomain_name == a.name
        && a.identity[0].type == "SystemAssigned"
        && a.tags["project"] == "spa"
      )
    ])
    error_message = "Every account is Entra-only, with its own subdomain and identity, and tagged."
  }

  assert {
    condition = (
      azurerm_cognitive_deployment.chat[0].cognitive_account_id == azurerm_cognitive_account.ai["openai"].id
      && [azurerm_cognitive_deployment.chat[0].model[0].format, azurerm_cognitive_deployment.chat[0].model[0].name, azurerm_cognitive_deployment.chat[0].model[0].version] == ["OpenAI", "gpt-5.4-mini", "2026-03-17"]
      && [azurerm_cognitive_deployment.chat[0].sku[0].name, azurerm_cognitive_deployment.chat[0].sku[0].capacity] == ["GlobalStandard", 20]
      && azurerm_cognitive_deployment.chat[0].version_upgrade_option == "NoAutoUpgrade"
    )
    error_message = "The chat deployment is exactly the approved model, version and SKU at 10K tokens a minute."
  }

  assert {
    condition = (
      azurerm_cognitive_deployment.embeddings[0].cognitive_account_id == azurerm_cognitive_account.ai["openai"].id
      && [azurerm_cognitive_deployment.embeddings[0].model[0].format, azurerm_cognitive_deployment.embeddings[0].model[0].name, azurerm_cognitive_deployment.embeddings[0].model[0].version] == ["OpenAI", "text-embedding-3-large", "1"]
      && [azurerm_cognitive_deployment.embeddings[0].sku[0].name, azurerm_cognitive_deployment.embeddings[0].sku[0].capacity] == ["Standard", 10]
      && azurerm_cognitive_deployment.embeddings[0].version_upgrade_option == "NoAutoUpgrade"
    )
    error_message = "The embedding deployment stays regional, pinned, at 10K tokens a minute."
  }

  assert {
    condition = (
      { for k, g in azurerm_role_assignment.worker_ai : k => [g.scope, g.role_definition_name, g.principal_id, g.principal_type] } == {
        safety   = [azurerm_cognitive_account.ai["safety"].id, "Cognitive Services User", azurerm_user_assigned_identity.runtime["worker"].principal_id, "ServicePrincipal"]
        language = [azurerm_cognitive_account.ai["language"].id, "Cognitive Services User", azurerm_user_assigned_identity.runtime["worker"].principal_id, "ServicePrincipal"]
        openai   = [azurerm_cognitive_account.ai["openai"].id, "Cognitive Services OpenAI User", azurerm_user_assigned_identity.runtime["worker"].principal_id, "ServicePrincipal"]
      }
    )
    error_message = "Exactly three grants: each to the worker, with its own role, on its own account."
  }

  assert {
    condition = (
      output.ai.content_safety_endpoint == "https://cs-mock.cognitiveservices.azure.com/"
      && output.ai.language_endpoint == "https://lang-mock.cognitiveservices.azure.com/"
      && output.ai.openai_endpoint == "https://oai-mock.cognitiveservices.azure.com/"
      && output.ai.chat_deployment == "chat"
      && output.ai.embedding_deployment == "embeddings"
    )
    error_message = "The endpoints and deployment names are published for the first-call work."
  }
}

# --- Live AI, for the consume job only -----------------

run "live_ai_reaches_consume_only" {
  command = apply

  variables {
    image_digest     = "sha256:0000000000000000000000000000000000000000000000000000000000000001"
    ai_control_plane = true
    ledger = {
      table_endpoint         = "https://stspaldgabc123.table.core.windows.net"
      table_name             = "spendledger"
      snapshot_container_url = "https://stspaldgabc123.blob.core.windows.net/ledger-snapshots"
      owner_object_id        = "00000000-0000-0000-0000-000000000003"
    }
    ai_mode      = "azure"
    agent_prompt = "dup-investigate-a5/6"
  }

  assert {
    condition = {
      for e in azurerm_container_app_job.this["worker"].template[0].container[0].env :
      e.name => e.value if startswith(e.name, "SPA_AI_") || startswith(e.name, "SPA_AGENT_")
      } == {
      SPA_AI_MODE                 = "azure"
      SPA_AI_OPENAI_ENDPOINT      = "https://oai-mock.cognitiveservices.azure.com/"
      SPA_AI_SAFETY_ENDPOINT      = "https://cs-mock.cognitiveservices.azure.com/"
      SPA_AI_LANGUAGE_ENDPOINT    = "https://lang-mock.cognitiveservices.azure.com/"
      SPA_AI_CHAT_DEPLOYMENT      = "chat"
      SPA_AI_EMBEDDING_DEPLOYMENT = "embeddings"
      SPA_AI_AZURE_CLIENT_ID      = "00000000-0000-0000-0000-0000000000f2"
      SPA_AGENT_PROMPT            = "dup-investigate-a5/6"
    }
    error_message = "Consume carries exactly the eight AI settings, with the worker's client ID."
  }

  assert {
    condition = alltrue([
      for name, job in azurerm_container_app_job.this : name == "worker" || alltrue([
        for e in job.template[0].container[0].env :
        !startswith(e.name, "SPA_AI_") && !startswith(e.name, "SPA_AGENT_")
      ])
    ])
    error_message = "No job but consume gets AI settings."
  }

  assert {
    condition = alltrue([
      for e in azurerm_container_app.api[0].template[0].container[0].env :
      !startswith(e.name, "SPA_AI_") && !startswith(e.name, "SPA_AGENT_")
    ])
    error_message = "The API never gets AI settings."
  }
}

run "ai_is_fake_by_default" {
  command = apply

  variables {
    image_digest     = "sha256:0000000000000000000000000000000000000000000000000000000000000001"
    ai_control_plane = true
  }

  assert {
    condition = alltrue([
      for job in azurerm_container_app_job.this : alltrue([
        for e in job.template[0].container[0].env :
        !startswith(e.name, "SPA_AI_") && !startswith(e.name, "SPA_AGENT_")
      ])
    ])
    error_message = "Without ai_mode azure no job gets AI settings: consume stays fake."
  }
}

run "live_ai_needs_the_control_plane" {
  command = plan

  variables {
    image_digest = "sha256:0000000000000000000000000000000000000000000000000000000000000001"
    ledger = {
      table_endpoint         = "https://stspaldgabc123.table.core.windows.net"
      table_name             = "spendledger"
      snapshot_container_url = "https://stspaldgabc123.blob.core.windows.net/ledger-snapshots"
      owner_object_id        = "00000000-0000-0000-0000-000000000003"
    }
    ai_mode = "azure"
  }

  expect_failures = [azurerm_container_app_job.this]
}

run "live_ai_needs_the_ledger" {
  command = plan

  variables {
    image_digest     = "sha256:0000000000000000000000000000000000000000000000000000000000000001"
    ai_control_plane = true
    ai_mode          = "azure"
  }

  expect_failures = [azurerm_container_app_job.this]
}

run "ai_mode_is_validated" {
  command = plan

  variables {
    ai_mode = "live"
  }

  expect_failures = [var.ai_mode]
}

run "agent_prompt_is_validated" {
  command = plan

  variables {
    agent_prompt = "dup-investigate/1"
  }

  expect_failures = [var.agent_prompt]
}

# --- The one-time qualification job (agent-check) -------------------------------------------

run "agent_check_exists_without_a_subject" {
  command = apply

  variables {
    image_digest = "sha256:0000000000000000000000000000000000000000000000000000000000000001"
  }

  assert {
    condition = (
      jsonencode(azurerm_container_app_job.this["agent-check"].template[0].container[0].command) == jsonencode(["python", "-m", "spa.jobs", "agent-check"])
      && length(azurerm_container_app_job.this["agent-check"].manual_trigger_config) == 1
      && azurerm_container_app_job.this["agent-check"].replica_timeout_in_seconds == 120
      && azurerm_container_app_job.this["agent-check"].replica_retry_limit == 0
      && contains(azurerm_container_app_job.this["agent-check"].identity[0].identity_ids, azurerm_user_assigned_identity.runtime["worker"].id)
      && [for e in azurerm_container_app_job.this["agent-check"].template[0].container[0].env : e.value if e.name == "SPA_DATABASE_URL"][0] == "postgresql+asyncpg://spa_worker@psql-mock.postgres.database.azure.com:5432/spa"
    )
    error_message = "agent-check is a fixed command, started by hand, as the worker, within 120 s, never retried."
  }

  assert {
    condition     = !contains([for e in azurerm_container_app_job.this["agent-check"].template[0].container[0].env : e.name], "SPA_AGENT_CHECK_SUBJECT")
    error_message = "Without a subject the job has no subject setting, and refuses before any database access."
  }
}

run "agent_check_subject_only_there_and_no_ai_or_ledger" {
  command = apply

  variables {
    image_digest        = "sha256:0000000000000000000000000000000000000000000000000000000000000001"
    ai_control_plane    = true
    agent_check_subject = "5555555555555555555555555555555555555555555555555555555555555555"
    ledger = {
      table_endpoint         = "https://stspaldgabc123.table.core.windows.net"
      table_name             = "spendledger"
      snapshot_container_url = "https://stspaldgabc123.blob.core.windows.net/ledger-snapshots"
      owner_object_id        = "00000000-0000-0000-0000-000000000003"
    }
    ai_mode = "azure"
  }

  assert {
    condition = {
      for name, job in azurerm_container_app_job.this : name => [
        for e in job.template[0].container[0].env : e.value if e.name == "SPA_AGENT_CHECK_SUBJECT"
      ]
      } == {
      worker        = []
      maintenance   = []
      daily         = []
      campaign      = []
      startup       = []
      "agent-check" = ["5555555555555555555555555555555555555555555555555555555555555555"]
    }
    error_message = "The subject reaches agent-check only."
  }

  assert {
    condition = alltrue([
      for e in azurerm_container_app_job.this["agent-check"].template[0].container[0].env :
      !startswith(e.name, "SPA_AI_") && !startswith(e.name, "SPA_LEDGER_")
      && (e.name == "SPA_AGENT_CHECK_SUBJECT" || !startswith(e.name, "SPA_AGENT_"))
    ])
    error_message = "agent-check gets no AI or ledger settings, even with all of them set."
  }

  assert {
    condition     = !contains([for e in azurerm_container_app.api[0].template[0].container[0].env : e.name], "SPA_AGENT_CHECK_SUBJECT")
    error_message = "The API never gets the subject."
  }
}

run "agent_check_subject_is_validated" {
  command = plan

  variables {
    agent_check_subject = "5555"
  }

  expect_failures = [var.agent_check_subject]
}

run "companies_house_key_absent_by_default" {
  command = apply

  variables {
    image_digest = "sha256:0000000000000000000000000000000000000000000000000000000000000001"
  }

  assert {
    condition = alltrue([
      for name, job in azurerm_container_app_job.this :
      length([for s in job.secret : s if s.name == "companies-house-key"]) == 0
      && !contains([for e in job.template[0].container[0].env : e.name], "COMPANIES_HOUSE_API_KEY")
    ])
    error_message = "With no secret name, no job gets the Companies House key."
  }
}

run "companies_house_key_reaches_the_worker_job_only" {
  command = apply

  variables {
    image_digest                = "sha256:0000000000000000000000000000000000000000000000000000000000000001"
    companies_house_secret_name = "spa-companies-house-key"
  }

  assert {
    condition = {
      for name, job in azurerm_container_app_job.this : name => [
        for e in job.template[0].container[0].env : e.secret_name if e.name == "COMPANIES_HOUSE_API_KEY"
      ]
      } == {
      worker        = ["companies-house-key"]
      maintenance   = []
      daily         = []
      campaign      = []
      startup       = []
      "agent-check" = []
    }
    error_message = "The key reaches the worker job only, by secret reference."
  }

  assert {
    condition = alltrue([
      for name, job in azurerm_container_app_job.this :
      length([for s in job.secret : s if s.name == "companies-house-key"]) == (name == "worker" ? 1 : 0)
    ])
    error_message = "Only the worker job holds the Key Vault reference."
  }

  assert {
    condition = [
      for s in azurerm_container_app_job.this["worker"].secret : s.key_vault_secret_id if s.name == "companies-house-key"
    ] == ["${azurerm_key_vault.this.vault_uri}secrets/spa-companies-house-key"]
    error_message = "The worker's reference names the configured secret."
  }

  assert {
    condition     = !contains([for e in azurerm_container_app.api[0].template[0].container[0].env : e.name], "COMPANIES_HOUSE_API_KEY")
    error_message = "The API never gets the key."
  }
}
