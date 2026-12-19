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
    condition     = output.runtime_principals == { spa_app = "00000000-0000-0000-0000-0000000000a1", spa_worker = "00000000-0000-0000-0000-0000000000a1", spa_dispatcher = "00000000-0000-0000-0000-0000000000a1" }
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

run "worker_queue_role" {
  command = apply

  assert {
    condition = (
      { for name, g in local.queue_grants : name => g.role if g.identity == "worker" } == {
        worker-process-work = "spa Queue Worker"
        worker-send-poison  = "Storage Queue Data Message Sender"
      }
      && !contains([for g in values(local.queue_grants) : g.role], "Storage Queue Data Message Processor")
    )
    error_message = "The worker's work-queue rights are the scoped queue worker role, never Message Processor."
  }
}

run "no_ledger_by_default" {
  command = apply

  variables {
    image_digest = "sha256:0000000000000000000000000000000000000000000000000000000000000001"
  }

  assert {
    condition = (
      length(azurerm_role_assignment.ledger) == 0
      && alltrue([
        for job in azurerm_container_app_job.this :
        !contains([for e in job.template[0].container[0].env : e.name], "SPA_LEDGER_TABLE_ENDPOINT")
      ])
    )
    error_message = "Without the ledger variable nothing grants or configures ledger access."
  }
}

run "ledger_for_the_worker_only" {
  command = apply

  variables {
    image_digest = "sha256:0000000000000000000000000000000000000000000000000000000000000001"
    ledger = {
      table_id               = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-bootstrap-uks/providers/Microsoft.Storage/storageAccounts/stspaldgabc123/tableServices/default/tables/spendledger"
      table_endpoint         = "https://stspaldgabc123.table.core.windows.net"
      table_name             = "spendledger"
      snapshot_container_id  = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-spa-bootstrap-uks/providers/Microsoft.Storage/storageAccounts/stspaldgabc123/blobServices/default/containers/ledger-snapshots"
      snapshot_container_url = "https://stspaldgabc123.blob.core.windows.net/ledger-snapshots"
      owner_object_id        = "00000000-0000-0000-0000-000000000003"
    }
  }

  assert {
    condition = (
      { for k, a in azurerm_role_assignment.ledger : k => [a.scope, a.role_definition_name] } == {
        table     = [var.ledger.table_id, "Storage Table Data Contributor"]
        snapshots = [var.ledger.snapshot_container_id, "Storage Blob Data Reader"]
      }
      && alltrue([for a in azurerm_role_assignment.ledger : a.principal_id == azurerm_user_assigned_identity.runtime["worker"].principal_id])
    )
    error_message = "Only the worker gets ledger rights: the table, and reading the snapshots (never writing them)."
  }

  assert {
    condition = alltrue([
      for name, job in azurerm_container_app_job.this :
      contains([for e in job.template[0].container[0].env : e.name], "SPA_LEDGER_TABLE_ENDPOINT") == (local.jobs[name].identity == "worker")
    ])
    error_message = "Only the worker identity's jobs carry the ledger settings; the maintenance identity has no ledger access."
  }
}

run "a_ledger_outside_azure_storage_is_refused" {
  command = plan

  variables {
    ledger = {
      table_id               = "/subscriptions/x/tables/spendledger"
      table_endpoint         = "http://127.0.0.1:10002"
      table_name             = "spendledger"
      snapshot_container_id  = "/subscriptions/x/containers/ledger-snapshots"
      snapshot_container_url = "https://stspaldgabc123.blob.core.windows.net/ledger-snapshots"
      owner_object_id        = "00000000-0000-0000-0000-000000000003"
    }
  }

  expect_failures = [var.ledger]
}
