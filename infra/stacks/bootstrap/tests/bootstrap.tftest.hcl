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
      id = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-mock/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-mock"
    }
  }
  mock_resource "azurerm_monitor_action_group" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-mock/providers/Microsoft.Insights/actionGroups/ag-mock" }
  }
}
mock_provider "random" {}

# Each identity its own principal, so a grant to the wrong one fails its assertion.
override_resource {
  target = module.identity["plan"].azurerm_user_assigned_identity.this
  values = {
    id           = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-mock/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-plan"
    principal_id = "00000000-0000-0000-0000-0000000000a1"
    client_id    = "00000000-0000-0000-0000-0000000000c1"
  }
}

override_resource {
  target = module.identity["deploy"].azurerm_user_assigned_identity.this
  values = {
    id           = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-mock/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-deploy"
    principal_id = "00000000-0000-0000-0000-0000000000a2"
    client_id    = "00000000-0000-0000-0000-0000000000c2"
  }
}

override_resource {
  target = module.identity["migrate"].azurerm_user_assigned_identity.this
  values = {
    id           = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-mock/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-migrate"
    principal_id = "00000000-0000-0000-0000-0000000000a3"
    client_id    = "00000000-0000-0000-0000-0000000000c3"
  }
}

override_resource {
  target = module.identity["checkpoint"].azurerm_user_assigned_identity.this
  values = {
    id           = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-mock/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-checkpoint"
    principal_id = "00000000-0000-0000-0000-0000000000a4"
    client_id    = "00000000-0000-0000-0000-0000000000c4"
  }
}

override_resource {
  target = module.identity["reaper"].azurerm_user_assigned_identity.this
  values = {
    id           = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-mock/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-reaper"
    principal_id = "00000000-0000-0000-0000-0000000000a5"
    client_id    = "00000000-0000-0000-0000-0000000000c5"
  }
}

override_resource {
  target = module.identity["cost"].azurerm_user_assigned_identity.this
  values = {
    id           = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-mock/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-cost"
    principal_id = "00000000-0000-0000-0000-0000000000a6"
    client_id    = "00000000-0000-0000-0000-0000000000c6"
  }
}

# The ledger's container, distinct from every other container.
override_resource {
  target = module.ledger.azurerm_storage_container.this
  values = { id = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-mock/providers/Microsoft.Storage/storageAccounts/stspaldgabc123/blobServices/default/containers/ledger-snapshots" }
}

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

  assert {
    condition = (
      # Before "roleAssignments/delete" is the write rule, after it the delete rule.
      strcontains(split("roleAssignments/delete", azurerm_role_assignment.window_constrained_rbac_admin["deploy"].condition)[0], azurerm_role_definition.queue_worker.role_definition_id)
      && !strcontains(split("roleAssignments/delete", azurerm_role_assignment.window_constrained_rbac_admin["deploy"].condition)[0], "8a0f0c08-91a1-4084-bc3d-661d67233fed")
      && alltrue([
        for a in azurerm_role_assignment.window_constrained_rbac_admin : (
          strcontains(split("roleAssignments/delete", a.condition)[1], "8a0f0c08-91a1-4084-bc3d-661d67233fed")
          && strcontains(split("roleAssignments/delete", a.condition)[1], azurerm_role_definition.queue_worker.role_definition_id)
        )
      ])
    )
    error_message = "The deployer may grant the queue worker role and never Message Processor; both may still be removed."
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

  variables {
    ledger_worker_principal_id = "00000000-0000-0000-0000-0000000000b7"
  }

  assert {
    condition = (
      length(distinct(concat([for i in module.identity : i.principal_id], [var.operator_object_id, var.ledger_worker_principal_id]))) == 8
      && length(distinct(concat(values(module.ledger.container_ids), values(module.data.container_ids), [module.ledger.table_ids["spendledger"]]))) == 3
    )
    error_message = "Fixture: every identity and every ledger and data scope is distinguishable."
  }

  assert {
    condition = (
      { for k, a in azurerm_role_assignment.owner_ledger : k => [a.scope, a.role_definition_name, a.principal_id] } == {
        table     = [module.ledger.table_ids["spendledger"], "Storage Table Data Contributor", var.operator_object_id]
        snapshots = [module.ledger.container_ids["ledger-snapshots"], "Storage Blob Data Reader", var.operator_object_id]
      }
    )
    error_message = "The owner writes the table and only reads the snapshots."
  }

  assert {
    condition = (
      { for k, a in azurerm_role_assignment.cost_ledger : k => [a.scope, a.role_definition_name, a.principal_id, a.principal_type] } == {
        table     = [module.ledger.table_ids["spendledger"], "Storage Table Data Reader", module.identity["cost"].principal_id, "ServicePrincipal"]
        snapshots = [module.ledger.container_ids["ledger-snapshots"], "Storage Blob Data Contributor", module.identity["cost"].principal_id, "ServicePrincipal"]
      }
    )
    error_message = "gh-cost reads the table, never writes it, and writes only the snapshot container."
  }

  assert {
    condition = (
      { for k, a in azurerm_role_assignment.worker_ledger : k => [a.scope, a.role_definition_name, a.principal_id, a.principal_type] } == {
        table     = [module.ledger.table_ids["spendledger"], "Storage Table Data Contributor", "00000000-0000-0000-0000-0000000000b7", "ServicePrincipal"]
        snapshots = [module.ledger.container_ids["ledger-snapshots"], "Storage Blob Data Reader", "00000000-0000-0000-0000-0000000000b7", "ServicePrincipal"]
      }
    )
    error_message = "The verified worker gets the table and reads the snapshots, never writes them."
  }

  assert {
    condition = alltrue([
      for a in azurerm_role_assignment.window_constrained_rbac_admin : a.scope == azurerm_resource_group.window.id
    ])
    error_message = "No workflow identity may grant or remove roles at the ledger: its grants are the owner's."
  }

  assert {
    condition = alltrue([
      for a in concat(values(azurerm_role_assignment.owner_ledger), values(azurerm_role_assignment.cost_ledger), values(azurerm_role_assignment.worker_ledger)) :
      !contains(["Owner", "Contributor", "Storage Account Contributor", "Storage Table Data Owner"], a.role_definition_name)
    ])
    error_message = "No ledger grant manages the account or its keys."
  }
}

run "no_worker_ledger_rights_until_verified" {
  command = apply

  assert {
    condition     = length(azurerm_role_assignment.worker_ledger) == 0
    error_message = "Without the verified worker object ID nobody else gets the worker's ledger rights."
  }
}

run "a_worker_that_is_not_an_object_id_is_refused" {
  command = plan

  variables {
    ledger_worker_principal_id = "id-spa-worker"
  }

  expect_failures = [var.ledger_worker_principal_id]
}

run "queue_worker_role_is_least_privilege" {
  command = apply

  assert {
    condition = (
      toset(azurerm_role_definition.queue_worker.permissions[0].actions) == toset(["Microsoft.Storage/storageAccounts/queueServices/queues/read"])
      && toset(azurerm_role_definition.queue_worker.permissions[0].data_actions) == toset([
        "Microsoft.Storage/storageAccounts/queueServices/queues/messages/read",
        "Microsoft.Storage/storageAccounts/queueServices/queues/messages/write",
        "Microsoft.Storage/storageAccounts/queueServices/queues/messages/process/action",
      ])
      && toset(azurerm_role_definition.queue_worker.assignable_scopes) == toset([azurerm_resource_group.window.id])
    )
    error_message = "The queue worker reads the queue's properties and handles single messages; it never deletes the queue or writes its metadata."
  }

  assert {
    condition     = !contains(azurerm_role_definition.queue_worker.permissions[0].data_actions, "Microsoft.Storage/storageAccounts/queueServices/queues/messages/delete")
    error_message = "The queue worker can't clear the queue (messages/delete)."
  }

  assert {
    condition     = azurerm_role_definition.queue_worker.role_definition_id == "fe6abb15-63df-5d37-9d98-dfdba6100c23"
    error_message = "The role's ID is the one the queue transition derives (uuidv5 of https://spa/roles/queue-worker)."
  }
}

# The AI roles: Cognitive Services User and Cognitive Services OpenAI User.
run "no_ai_delegation_by_default" {
  command = apply

  assert {
    condition = alltrue([
      for a in azurerm_role_assignment.window_constrained_rbac_admin : (
        !strcontains(a.condition, "a97b65f3-24c7-4388-baec-2e87135dc908")
        && !strcontains(a.condition, "5e0bd9bd-7b93-4f28-af87-19fc36ad61bd")
      )
    ])
    error_message = "Without the AI control plane neither identity may grant or remove an AI role."
  }
}

run "ai_delegation_when_enabled" {
  command = apply

  variables {
    ai_control_plane = true
  }

  assert {
    condition = alltrue([
      for role in ["a97b65f3-24c7-4388-baec-2e87135dc908", "5e0bd9bd-7b93-4f28-af87-19fc36ad61bd"] : (
        strcontains(split("roleAssignments/delete", azurerm_role_assignment.window_constrained_rbac_admin["deploy"].condition)[0], role)
        && alltrue([
          for a in azurerm_role_assignment.window_constrained_rbac_admin :
          strcontains(split("roleAssignments/delete", a.condition)[1], role)
        ])
      )
    ])
    error_message = "The deployer may grant and remove both AI roles; the reaper may remove them."
  }

  assert {
    condition = (
      !strcontains(azurerm_role_assignment.window_constrained_rbac_admin["reaper"].condition, "@Request[")
      && alltrue([
        for a in azurerm_role_assignment.window_constrained_rbac_admin : (
          strcontains(a.condition, "'ServicePrincipal'")
          && !strcontains(a.condition, "8e3af657-a8ff-443c-a75c-2fe8c4bcb635")
          && !strcontains(a.condition, "b24988ac-6180-42a0-ab88-20f7382dd24c")
          && !strcontains(a.condition, "18d7d88d-d35e-4fb5-a5c3-7773c20a72d9")
          # Cognitive Services Contributor and OpenAI Contributor stay out.
          && !strcontains(a.condition, "25fbc0a9-bd7c-42a3-aa1a-3b75d497ee68")
          && !strcontains(a.condition, "a001fd3d-188f-4b5d-821b-7da978bf7442")
        )
      ])
    )
    error_message = "The reaper still only removes, and nothing beyond the two AI roles is added."
  }

  assert {
    condition     = length(regexall("[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", split("roleAssignments/delete", azurerm_role_assignment.window_constrained_rbac_admin["deploy"].condition)[0])) == 8
    error_message = "The deployer's grantable set gains exactly the two AI roles."
  }
}
