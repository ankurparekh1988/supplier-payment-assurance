# The bootstrap with mock providers: names, identities, scopes and retention. Nothing reaches Azure.
mock_provider "azurerm" {
  mock_data "azurerm_client_config" {
    defaults = {
      subscription_id = "00000000-0000-0000-0000-000000000001"
      tenant_id       = "00000000-0000-0000-0000-000000000002"
    }
  }

  # Well-formed IDs, as the provider parses them.
  mock_resource "azurerm_resource_group" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-mock" }
  }
  mock_resource "azurerm_storage_account" {
    defaults = {
      id                     = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-mock/providers/Microsoft.Storage/storageAccounts/stmock"
      primary_blob_endpoint  = "https://stmock.blob.core.windows.net/"
      primary_table_endpoint = "https://stmock.table.core.windows.net/"
    }
  }
  mock_resource "azurerm_storage_table" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-mock/providers/Microsoft.Storage/storageAccounts/stmock/tableServices/default/tables/spendledger" }
  }
  mock_resource "azurerm_storage_container" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-mock/providers/Microsoft.Storage/storageAccounts/stmock/blobServices/default/containers/mock" }
  }
  mock_resource "azurerm_user_assigned_identity" {
    defaults = {
      id           = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-mock/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-mock"
      principal_id = "00000000-0000-0000-0000-0000000000a1"
      client_id    = "00000000-0000-0000-0000-0000000000c1"
    }
  }
  mock_resource "azurerm_monitor_action_group" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-mock/providers/Microsoft.Insights/actionGroups/ag-mock" }
  }
}
mock_provider "random" {}

override_resource {
  target = random_string.suffix
  values = { result = "abc123" }
}

variables {
  github_repository    = "owner/supplier-payment-assurance"
  github_owner_id      = 1
  github_repository_id = 2
  operator_object_id   = "00000000-0000-0000-0000-000000000003"
  alert_email          = "owner@example.com"
  monthly_budget       = 40
}

run "layout" {
  command = apply

  assert {
    condition = (
      azurerm_resource_group.bootstrap.name == "rg-spa-bootstrap-uks"
      && azurerm_resource_group.window.name == "rg-spa-dev-uks"
    )
    error_message = "The persistent and window resource groups have their fixed names."
  }

  assert {
    condition = alltrue([
      for group in [azurerm_resource_group.bootstrap, azurerm_resource_group.window] :
      group.tags["project"] == "spa" && group.tags["managed-by"] == "terraform"
    ])
    error_message = "Every group carries the project and managed-by tags."
  }

  assert {
    condition     = toset(keys(module.data.container_ids)) == toset(["window-checkpoints", "checkpoint-status", "reference-data"])
    error_message = "The data account holds exactly the checkpoint, status and reference containers."
  }

  assert {
    condition     = toset(keys(module.state.extra_container_ids)) == toset(["release-manifests"])
    error_message = "Release manifests are kept with the state."
  }
}

run "one_subject_per_identity" {
  command = apply

  assert {
    condition     = toset(keys(module.identity)) == toset(["plan", "deploy", "migrate", "checkpoint", "reaper", "cost"])
    error_message = "Exactly the six workflow identities exist."
  }

  assert {
    condition = alltrue([
      for role, identity in module.identity :
      length(identity.federated_subjects) == 1
    ])
    error_message = "Each identity trusts exactly one subject."
  }

  assert {
    condition = (
      module.identity["deploy"].federated_subjects["dev-infra"] == "repo:owner@1/supplier-payment-assurance@2:environment:dev-infra"
      && module.identity["checkpoint"].federated_subjects["dev-checkpoint"] == "repo:owner@1/supplier-payment-assurance@2:environment:dev-checkpoint"
    )
    error_message = "Subjects use the immutable owner and repository IDs and one environment each."
  }

  assert {
    condition = length(distinct(flatten([
      for identity in module.identity : values(identity.federated_subjects)
    ]))) == 6
    error_message = "No two identities share a subject."
  }
}

run "scoped_rights" {
  command = apply

  assert {
    condition = (
      azurerm_role_assignment.plan_state_lease.scope == module.state.container_id
      && toset([for a in azurerm_role_assignment.plan_reader : a.role_definition_name]) == toset(["Reader"])
    )
    error_message = "gh-plan reads, and writes only the state container (for the lease)."
  }

  assert {
    condition = (
      azurerm_role_assignment.deploy_window.scope == azurerm_resource_group.window.id
      && azurerm_role_assignment.reaper_window.scope == azurerm_resource_group.window.id
      && contains(azurerm_role_definition.window_deployer.permissions[0].not_actions, "Microsoft.Resources/subscriptions/resourceGroups/delete")
      && contains(azurerm_role_definition.window_reaper.permissions[0].not_actions, "Microsoft.Resources/subscriptions/resourceGroups/delete")
    )
    error_message = "Deploy and reaper work in the window group only, and neither may delete the group."
  }

  assert {
    condition = (
      !contains(azurerm_role_definition.window_reaper.permissions[0].actions, "*")
      && contains(azurerm_role_definition.window_reaper.permissions[0].not_actions, "Microsoft.Authorization/*")
    )
    error_message = "The reaper only reads and deletes; role assignments only through its delete-only condition."
  }

  assert {
    condition = (
      toset([for a in azurerm_role_assignment.checkpoint_writer : a.scope]) == toset([
        module.data.container_ids["window-checkpoints"], module.data.container_ids["checkpoint-status"],
      ])
      && toset([for a in azurerm_role_assignment.reaper_status_reader : a.role_definition_name]) == toset(["Storage Blob Data Reader"])
      && toset([for a in azurerm_role_assignment.deploy_checkpoint_reader : a.role_definition_name]) == toset(["Storage Blob Data Reader"])
    )
    error_message = "Only gh-checkpoint writes checkpoints and proofs; the reaper and the restoring administrator only read."
  }

  assert {
    condition = alltrue([
      for a in azurerm_role_assignment.cost :
      contains(["Reader", "Cost Management Reader"], a.role_definition_name)
    ])
    error_message = "gh-cost only reads."
  }

  assert {
    condition     = azurerm_role_assignment.cost_status_reader.role_definition_name == "Storage Blob Data Reader"
    error_message = "gh-cost reads proofs only, for the checkpoint notices."
  }

  assert {
    condition = (
      toset(keys(azurerm_role_assignment.release_manifest_reader)) == toset(["plan", "cost"])
      && alltrue([for a in azurerm_role_assignment.release_manifest_reader : a.role_definition_name == "Storage Blob Data Reader" && a.scope == module.state.extra_container_ids["release-manifests"]])
    )
    error_message = "gh-plan (the open's resume pin) and gh-cost (window days) only read the release manifests."
  }
}

run "delegation_is_limited" {
  command = apply

  assert {
    condition = (
      !strcontains(azurerm_role_assignment.window_constrained_rbac_admin["reaper"].condition, "@Request[")
      && strcontains(azurerm_role_assignment.window_constrained_rbac_admin["deploy"].condition, "@Request[")
    )
    error_message = "Only the deployer may grant a role; the reaper may only remove one."
  }

  assert {
    condition = alltrue([
      for a in azurerm_role_assignment.window_constrained_rbac_admin : (
        strcontains(a.condition, "7f951dda-4ed3-4680-a7ca-43fe172d538d")
        && strcontains(a.condition, "'ServicePrincipal'")
        # Owner, Contributor and User Access Administrator are never delegable.
        && !strcontains(a.condition, "8e3af657-a8ff-443c-a75c-2fe8c4bcb635")
        && !strcontains(a.condition, "b24988ac-6180-42a0-ab88-20f7382dd24c")
        && !strcontains(a.condition, "18d7d88d-d35e-4fb5-a5c3-7773c20a72d9")
      )
    ])
    error_message = "Role assignment rights cover only the allow-listed roles, for service principals."
  }
}

run "retention" {
  command = apply

  assert {
    condition     = module.data.storage_account_name == "stspadataabc123"
    error_message = "Persistent accounts get their names from the shared suffix."
  }
}

run "checkpoint_retention_is_fixed" {
  command = plan

  variables {
    checkpoint_retention_days = 30
  }

  expect_failures = [var.checkpoint_retention_days]
}

run "budget_covers_only_spa_groups" {
  command = apply

  # The subscription is shared with other projects: SPA's budget counts only SPA's groups.
  assert {
    condition = (
      toset(module.cost_guardrail.budget_resource_groups) == toset([azurerm_resource_group.bootstrap.name, azurerm_resource_group.window.name])
    )
    error_message = "The budget is filtered to exactly the bootstrap and window resource groups."
  }
}

run "budget_alerts_match_the_approved_thresholds" {
  command = apply

  # The amount is the billing-currency equivalent of US$25 (C$35.09 at 1.4036 here). Alerts
  # are due at US$15, 22.50 and 25 actual and US$30 forecast: C$21.05, 31.58, 35.09, 42.11.
  variables {
    monthly_budget = 35.09
  }

  assert {
    condition = (
      toset([for a in module.cost_guardrail.budget_alerts : "${a.type} ${a.threshold}"])
      == toset(["Actual 60", "Actual 90", "Actual 100", "Forecasted 120"])
    )
    error_message = "Whole percentages of the US$25 amount: 60, 90 and 100 actual, 120 forecast."
  }

  assert {
    condition = (
      toset([for a in module.cost_guardrail.budget_alerts : "${a.type} ${format("%.2f", a.amount)}"])
      == toset(["Actual 21.05", "Actual 31.58", "Actual 35.09", "Forecasted 42.11"])
    )
    error_message = "The alerts fall at the approved amounts in the billing currency."
  }
}

run "ledger" {
  command = apply

  assert {
    condition = (
      toset(keys(module.ledger.table_ids)) == toset(["spendledger"])
      && toset(keys(module.ledger.container_ids)) == toset(["ledger-snapshots"])
      && module.ledger.storage_account_name == "stspaldgabc123"
    )
    error_message = "The ledger account holds exactly the ledger table and the snapshot container."
  }

  assert {
    condition = (
      output.ledger.table_endpoint == "https://stmock.table.core.windows.net"
      && output.ledger.snapshot_container_url == "https://stmock.blob.core.windows.net/ledger-snapshots"
      && output.ledger.owner_object_id == "00000000-0000-0000-0000-000000000003"
    )
    error_message = "The output is what the platform's ledger variable takes."
  }
}

run "ledger_rights_are_exact" {
  command = apply

  assert {
    condition = (
      { for k, a in azurerm_role_assignment.owner_ledger : k => [a.scope, a.role_definition_name, a.principal_id] } == {
        table     = [module.ledger.table_ids["spendledger"], "Storage Table Data Contributor", "00000000-0000-0000-0000-000000000003"]
        snapshots = [module.ledger.container_ids["ledger-snapshots"], "Storage Blob Data Reader", "00000000-0000-0000-0000-000000000003"]
      }
    )
    error_message = "The owner writes the table and only reads the snapshots."
  }

  assert {
    condition = (
      { for k, a in azurerm_role_assignment.cost_ledger : k => [a.scope, a.role_definition_name] } == {
        table     = [module.ledger.table_ids["spendledger"], "Storage Table Data Reader"]
        snapshots = [module.ledger.container_ids["ledger-snapshots"], "Storage Blob Data Contributor"]
      }
    )
    error_message = "gh-cost reads the table, never writes it, and writes only the snapshot container."
  }

  assert {
    condition = (
      toset(keys(azurerm_role_assignment.ledger_constrained_rbac_admin)) == toset(["deploy-table", "deploy-snapshots", "reaper-table", "reaper-snapshots"])
      && strcontains(azurerm_role_assignment.ledger_constrained_rbac_admin["deploy-table"].condition, "0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3")
      && !strcontains(azurerm_role_assignment.ledger_constrained_rbac_admin["deploy-table"].condition, "2a2b9908-6ea1-4ae2-8e65-a410df84e7d1")
      && strcontains(azurerm_role_assignment.ledger_constrained_rbac_admin["deploy-snapshots"].condition, "2a2b9908-6ea1-4ae2-8e65-a410df84e7d1")
      && !strcontains(azurerm_role_assignment.ledger_constrained_rbac_admin["deploy-snapshots"].condition, "0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3")
      && alltrue([for a in azurerm_role_assignment.ledger_constrained_rbac_admin : strcontains(a.condition, "'ServicePrincipal'")])
    )
    error_message = "The platform may grant the worker only its one role at each ledger scope, to service principals."
  }

  assert {
    condition = (
      !strcontains(azurerm_role_assignment.ledger_constrained_rbac_admin["reaper-table"].condition, "@Request[")
      && !strcontains(azurerm_role_assignment.ledger_constrained_rbac_admin["reaper-snapshots"].condition, "@Request[")
      && strcontains(azurerm_role_assignment.ledger_constrained_rbac_admin["deploy-table"].condition, "@Request[")
    )
    error_message = "Only the deployer may grant; the reaper may only remove."
  }

  assert {
    condition = alltrue([
      for a in concat(values(azurerm_role_assignment.owner_ledger), values(azurerm_role_assignment.cost_ledger)) :
      !contains(["Owner", "Contributor", "Storage Account Contributor", "Storage Table Data Owner"], a.role_definition_name)
    ])
    error_message = "No ledger grant manages the account or its keys."
  }
}

run "queue_worker_role_is_least_privilege" {
  command = apply

  assert {
    condition = (
      toset(azurerm_role_definition.queue_worker.permissions[0].actions) == toset(["Microsoft.Storage/storageAccounts/queueServices/queues/read"])
      && toset(azurerm_role_definition.queue_worker.permissions[0].data_actions) == toset([
        "Microsoft.Storage/storageAccounts/queueServices/queues/messages/read",
        "Microsoft.Storage/storageAccounts/queueServices/queues/messages/add/action",
        "Microsoft.Storage/storageAccounts/queueServices/queues/messages/write",
        "Microsoft.Storage/storageAccounts/queueServices/queues/messages/process/action",
        "Microsoft.Storage/storageAccounts/queueServices/queues/messages/delete",
      ])
      && toset(azurerm_role_definition.queue_worker.assignable_scopes) == toset([azurerm_resource_group.window.id])
    )
    error_message = "The queue worker reads the queue's properties and handles its messages; it never deletes the queue or writes its metadata."
  }

  assert {
    condition     = strcontains(azurerm_role_assignment.window_constrained_rbac_admin["deploy"].condition, azurerm_role_definition.queue_worker.role_definition_id)
    error_message = "The platform may grant the queue worker role."
  }
}
