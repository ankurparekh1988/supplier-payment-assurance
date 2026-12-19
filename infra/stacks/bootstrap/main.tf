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

locals {
  subscription_scope = "/subscriptions/${data.azurerm_client_config.current.subscription_id}"

  tags = merge(var.tags, {
    project    = var.name_prefix
    managed-by = "terraform"
  })

  # Built-in role IDs, the same in every tenant. The platform may assign exactly these, and
  # only to service principals (its managed identities); never Owner, Contributor or a user.
  delegable_roles = {
    "AcrPull"                      = "7f951dda-4ed3-4680-a7ca-43fe172d538d"
    "Key Vault Secrets Officer"    = "b86a8fe4-44ce-4948-aee5-eccb2c155cd7"
    "Key Vault Secrets User"       = "4633458b-17de-408a-b874-0445c86b69e6"
    "Monitoring Metrics Publisher" = "3913510d-42f4-4e42-8a64-420c390055eb"
    # No longer granted (the queue worker role replaces it); listed so a deploy can remove the
    # assignment an earlier window made.
    "Storage Queue Data Message Processor" = "8a0f0c08-91a1-4084-bc3d-661d67233fed"
    "Storage Queue Data Message Sender"    = "c6a89b2d-59bc-44d0-9896-0f6e12d7b80a"
    "Queue Worker"                         = local.queue_worker_role_guid
  }
  queue_worker_role_guid = uuidv5("url", "https://${var.name_prefix}/roles/queue-worker")
  delegable_role_ids     = join(", ", values(local.delegable_roles))

  # Each identity signs in only from its own GitHub environment, so the job that holds one
  # can't mint a token for another. Reviewers on those environments gate every change.
  identities = {
    plan       = { environment = "${var.environment}-plan" }
    deploy     = { environment = "${var.environment}-infra" }
    migrate    = { environment = "${var.environment}-migrate" }
    checkpoint = { environment = "${var.environment}-checkpoint" }
    reaper     = { environment = "${var.environment}-reaper" }
    cost       = { environment = "${var.environment}-cost" }
  }
}

# Holds what outlives every window: state, checkpoints and the identities. The spend ledger's
# account arrives with its logic in SPA-39, not before it is needed.
resource "azurerm_resource_group" "bootstrap" {
  name     = "rg-${var.name_prefix}-bootstrap-${var.location_short}"
  location = var.location
  tags     = local.tags
}

# The window's resource group: created once here and kept, empty between windows. Close and
# the reaper destroy the resources in it, never the group or the rights scoped to it.
resource "azurerm_resource_group" "window" {
  name     = "rg-${var.name_prefix}-${var.environment}-${var.location_short}"
  location = var.location
  tags     = merge(local.tags, { environment = var.environment })

  lifecycle {
    prevent_destroy = true
  }
}

resource "random_string" "suffix" {
  length  = 6
  upper   = false
  special = false
}

module "state" {
  source = "../../modules/state-storage"

  name                  = substr("st${var.name_prefix}tf${random_string.suffix.result}", 0, 24)
  resource_group_name   = azurerm_resource_group.bootstrap.name
  location              = var.location
  retention_days        = var.state_retention_days
  extra_container_names = ["release-manifests"]
  tags                  = local.tags
}

# Checkpoints and their deletion proofs, and reference data. An archive and its manifest are
# kept 35 days from creation (plus a day's soft delete), however late they were verified.
module "data" {
  source = "../../modules/persistent-storage"

  name                = substr("st${var.name_prefix}data${random_string.suffix.result}", 0, 24)
  resource_group_name = azurerm_resource_group.bootstrap.name
  location            = var.location
  container_names     = ["window-checkpoints", "checkpoint-status", "reference-data"]
  soft_delete_days    = 1
  expiry_rules = {
    checkpoints = { prefix = "window-checkpoints/", days = var.checkpoint_retention_days }
  }
  tags = local.tags
}

module "identity" {
  source   = "../../modules/github-oidc-identity"
  for_each = local.identities

  name                 = "id-${var.name_prefix}-gh-${each.key}"
  resource_group_name  = azurerm_resource_group.bootstrap.name
  location             = var.location
  github_repository    = var.github_repository
  github_owner_id      = var.github_owner_id
  github_repository_id = var.github_repository_id
  tags                 = local.tags

  subjects = { (each.value.environment) = "environment:${each.value.environment}" }
}

# --- gh-plan: reads; takes the state lease, writes nothing else ------------------------------

resource "azurerm_role_assignment" "plan_reader" {
  for_each = {
    bootstrap = azurerm_resource_group.bootstrap.id
    window    = azurerm_resource_group.window.id
  }

  scope                = each.value
  role_definition_name = "Reader"
  principal_id         = module.identity["plan"].principal_id
  principal_type       = "ServicePrincipal"
}

# A plan of record takes the blob lease, and Azure can't grant the lease without the write.
resource "azurerm_role_assignment" "plan_state_lease" {
  scope                = module.state.container_id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = module.identity["plan"].principal_id
  principal_type       = "ServicePrincipal"
}

# Refreshing a container app or job reads its secret list, which Reader lacks. The secrets are
# Key Vault references, so this exposes references, not values.
resource "azurerm_role_definition" "plan_app_secrets" {
  name               = "${var.name_prefix} Container Apps Secret Lister"
  role_definition_id = uuidv5("url", "https://${var.name_prefix}/roles/container-apps-secret-lister")
  scope              = azurerm_resource_group.window.id
  description        = "List container app and job secrets, which Terraform needs to refresh them."

  permissions {
    actions = [
      "Microsoft.App/containerApps/listSecrets/action",
      "Microsoft.App/jobs/listSecrets/action",
    ]
  }

  assignable_scopes = [azurerm_resource_group.window.id]
}

resource "azurerm_role_assignment" "plan_app_secrets" {
  scope              = azurerm_resource_group.window.id
  role_definition_id = azurerm_role_definition.plan_app_secrets.role_definition_resource_id
  principal_id       = module.identity["plan"].principal_id
  principal_type     = "ServicePrincipal"
}

# --- gh-deploy: builds and destroys the window's resources, never the group ------------------

# Contributor without deleting the resource group: the group and the rights scoped to it
# outlive every window.
resource "azurerm_role_definition" "window_deployer" {
  name               = "${var.name_prefix} Window Deployer"
  role_definition_id = uuidv5("url", "https://${var.name_prefix}/roles/window-deployer")
  scope              = azurerm_resource_group.window.id
  description        = "Create, change and delete resources in the window group; never the group itself."

  permissions {
    actions = ["*"]
    not_actions = [
      "Microsoft.Authorization/*/Delete",
      "Microsoft.Authorization/*/Write",
      "Microsoft.Authorization/elevateAccess/Action",
      "Microsoft.Resources/subscriptions/resourceGroups/delete",
    ]
  }

  assignable_scopes = [azurerm_resource_group.window.id]
}

resource "azurerm_role_assignment" "deploy_window" {
  scope              = azurerm_resource_group.window.id
  role_definition_id = azurerm_role_definition.window_deployer.role_definition_resource_id
  principal_id       = module.identity["deploy"].principal_id
  principal_type     = "ServicePrincipal"
}

# --- gh-reaper: reads and deletes the window's resources, nothing else ------------------------

resource "azurerm_role_definition" "window_reaper" {
  name               = "${var.name_prefix} Window Reaper"
  role_definition_id = uuidv5("url", "https://${var.name_prefix}/roles/window-reaper")
  scope              = azurerm_resource_group.window.id
  description        = "Read and delete resources in the window group; never create, change or delete the group."

  permissions {
    actions = [
      "*/read",
      "*/delete",
      # Terraform purges a deleted vault so the next window can reuse its name.
      "Microsoft.KeyVault/locations/deletedVaults/purge/action",
    ]
    not_actions = [
      "Microsoft.Authorization/*",
      "Microsoft.Resources/subscriptions/resourceGroups/delete",
    ]
  }

  assignable_scopes = [azurerm_resource_group.window.id]
}

resource "azurerm_role_assignment" "reaper_window" {
  scope              = azurerm_resource_group.window.id
  role_definition_id = azurerm_role_definition.window_reaper.role_definition_resource_id
  principal_id       = module.identity["reaper"].principal_id
  principal_type     = "ServicePrincipal"
}

# --- Role assignments in the window group ------------------------------------------------------

locals {
  # Only the allow-listed roles, only for service principals.
  delegable_assignment = <<-EOT
    @Resource[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {${local.delegable_role_ids}}
    AND
    @Resource[Microsoft.Authorization/roleAssignments:PrincipalType] ForAnyOfAnyValues:StringEqualsIgnoreCase {'ServicePrincipal'}
  EOT
  role_conditions = {
    # The platform grants its managed identities their roles, and a destroy removes them.
    deploy = <<-EOT
      (
        (
          !(ActionMatches{'Microsoft.Authorization/roleAssignments/write'})
        )
        OR
        (
          @Request[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {${local.delegable_role_ids}}
          AND
          @Request[Microsoft.Authorization/roleAssignments:PrincipalType] ForAnyOfAnyValues:StringEqualsIgnoreCase {'ServicePrincipal'}
        )
      )
      AND
      (
        (
          !(ActionMatches{'Microsoft.Authorization/roleAssignments/delete'})
        )
        OR
        (
          ${local.delegable_assignment}
        )
      )
    EOT
    # The reaper only removes them; it never grants anything.
    reaper = <<-EOT
      (
        !(ActionMatches{'Microsoft.Authorization/roleAssignments/write'})
      )
      AND
      (
        (
          !(ActionMatches{'Microsoft.Authorization/roleAssignments/delete'})
        )
        OR
        (
          ${local.delegable_assignment}
        )
      )
    EOT
  }
}

resource "azurerm_role_assignment" "window_constrained_rbac_admin" {
  for_each = local.role_conditions

  scope                = azurerm_resource_group.window.id
  role_definition_name = "Role Based Access Control Administrator"
  principal_id         = module.identity[each.key].principal_id
  principal_type       = "ServicePrincipal"
  description          = "Allow-listed platform roles only, for service principals only."

  condition_version = "2.0"
  condition         = each.value
}

resource "azurerm_role_assignment" "state_writer" {
  for_each = toset(["deploy", "reaper"])

  scope                = module.state.container_id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = module.identity[each.key].principal_id
  principal_type       = "ServicePrincipal"
}

# A resumed open reads its window's records (image, restore pin); the cost report counts window
# days from the applies. Read only.
resource "azurerm_role_assignment" "release_manifest_reader" {
  for_each = toset(["plan", "cost"])

  scope                = module.state.extra_container_ids["release-manifests"]
  role_definition_name = "Storage Blob Data Reader"
  principal_id         = module.identity[each.key].principal_id
  principal_type       = "ServicePrincipal"
}

# Each apply or destroy writes its release manifest; rollback reads the previous one.
resource "azurerm_role_assignment" "release_manifests" {
  for_each = toset(["deploy", "reaper"])

  scope                = module.state.extra_container_ids["release-manifests"]
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = module.identity[each.key].principal_id
  principal_type       = "ServicePrincipal"
}

# The reaper deletes only on a recorded proof, which it reads and never writes.
resource "azurerm_role_assignment" "reaper_status_reader" {
  for_each = toset(["window-checkpoints", "checkpoint-status"])

  scope                = module.data.container_ids[each.value]
  role_definition_name = "Storage Blob Data Reader"
  principal_id         = module.identity["reaper"].principal_id
  principal_type       = "ServicePrincipal"
}

# --- gh-checkpoint and gh-migrate: database principals; checkpoint storage only --------------

# The close step writes the archive and its manifest, and after the restore verifies, the
# proof. Create-only in code; versioning makes a replacement detectable.
resource "azurerm_role_assignment" "checkpoint_writer" {
  for_each = toset(["window-checkpoints", "checkpoint-status"])

  scope                = module.data.container_ids[each.value]
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = module.identity["checkpoint"].principal_id
  principal_type       = "ServicePrincipal"
}

# The restore runs as the database administrator, in one job with the archive it restores:
# it finds the latest proved generation and downloads it. Read only; the archive never leaves
# Azure and the runner.
resource "azurerm_role_assignment" "deploy_checkpoint_reader" {
  for_each = toset(["window-checkpoints", "checkpoint-status"])

  scope                = module.data.container_ids[each.value]
  role_definition_name = "Storage Blob Data Reader"
  principal_id         = module.identity["deploy"].principal_id
  principal_type       = "ServicePrincipal"
}

# --- gh-cost: reads costs and resources, changes nothing --------------------------------------

resource "azurerm_role_assignment" "cost" {
  for_each = toset(["Reader", "Cost Management Reader"])

  scope                = local.subscription_scope
  role_definition_name = each.value
  principal_id         = module.identity["cost"].principal_id
  principal_type       = "ServicePrincipal"
}

# The cost report's checkpoint notices read each proof's expiry; nothing else.
resource "azurerm_role_assignment" "cost_status_reader" {
  scope                = module.data.container_ids["checkpoint-status"]
  role_definition_name = "Storage Blob Data Reader"
  principal_id         = module.identity["cost"].principal_id
  principal_type       = "ServicePrincipal"
}

# --- The worker's queue role -------------------------------------------------------------------

# Least privilege on one queue: the trigger reads the queue's properties, and the worker reads,
# publishes, renews (visibility), processes and deletes its messages. Never deletes the queue or
# writes its metadata. It replaces Message Processor and the two roles granted by hand.
resource "azurerm_role_definition" "queue_worker" {
  name               = "${var.name_prefix} Queue Worker"
  role_definition_id = local.queue_worker_role_guid
  scope              = azurerm_resource_group.window.id
  description        = "Read a queue's properties; read, add, update, process and delete its messages."

  permissions {
    actions = ["Microsoft.Storage/storageAccounts/queueServices/queues/read"]
    data_actions = [
      "Microsoft.Storage/storageAccounts/queueServices/queues/messages/read",
      "Microsoft.Storage/storageAccounts/queueServices/queues/messages/add/action",
      "Microsoft.Storage/storageAccounts/queueServices/queues/messages/write",
      "Microsoft.Storage/storageAccounts/queueServices/queues/messages/process/action",
      "Microsoft.Storage/storageAccounts/queueServices/queues/messages/delete",
    ]
  }

  assignable_scopes = [azurerm_resource_group.window.id]
}

# --- Spend ledger --------------------------------------------------------------------------------

# The durable AI spend ledger: one table, and the snapshots that check it. Keyless and locked
# like the data account; it outlives every window and every rebuild of the app or database.
module "ledger" {
  source = "../../modules/persistent-storage"

  name                = substr("st${var.name_prefix}ldg${random_string.suffix.result}", 0, 24)
  resource_group_name = azurerm_resource_group.bootstrap.name
  location            = var.location
  table_names         = ["spendledger"]
  container_names     = ["ledger-snapshots"]
  soft_delete_days    = 7
  tags                = local.tags
}

locals {
  ledger_table     = module.ledger.table_ids["spendledger"]
  ledger_snapshots = module.ledger.container_ids["ledger-snapshots"]

  # Built-in data roles, by ID.
  table_data_contributor = "0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3"
  blob_data_reader       = "2a2b9908-6ea1-4ae2-8e65-a410df84e7d1"

  # The worker's two ledger roles, each at its one scope. Its identity is rebuilt every window,
  # so the platform grants them; these are the only roles it may grant there.
  worker_ledger_roles = {
    table     = { scope = local.ledger_table, role = local.table_data_contributor }
    snapshots = { scope = local.ledger_snapshots, role = local.blob_data_reader }
  }
  ledger_delegation = merge([
    for scope_name, grant in local.worker_ledger_roles : {
      for who in ["deploy", "reaper"] : "${who}-${scope_name}" => merge(grant, { who = who })
    }
  ]...)
}

# The owner: ledger commands and local azure-mode sessions. Never writes snapshots.
resource "azurerm_role_assignment" "owner_ledger" {
  for_each = {
    table     = { scope = local.ledger_table, role = "Storage Table Data Contributor" }
    snapshots = { scope = local.ledger_snapshots, role = "Storage Blob Data Reader" }
  }

  scope                = each.value.scope
  role_definition_name = each.value.role
  principal_id         = var.operator_object_id
}

# gh-cost writes the snapshots and the health result; it reads the table and never writes it.
resource "azurerm_role_assignment" "cost_ledger" {
  for_each = {
    table     = { scope = local.ledger_table, role = "Storage Table Data Reader" }
    snapshots = { scope = local.ledger_snapshots, role = "Storage Blob Data Contributor" }
  }

  scope                = each.value.scope
  role_definition_name = each.value.role
  principal_id         = module.identity["cost"].principal_id
  principal_type       = "ServicePrincipal"
}

# The deployer grants the worker its role at each scope, and removes it at close; the reaper
# only removes. One role per scope, service principals only.
resource "azurerm_role_assignment" "ledger_constrained_rbac_admin" {
  for_each = local.ledger_delegation

  scope                = each.value.scope
  role_definition_name = "Role Based Access Control Administrator"
  principal_id         = module.identity[each.value.who].principal_id
  principal_type       = "ServicePrincipal"
  description          = "The worker's one ledger role at this scope, for service principals only."

  condition_version = "2.0"
  condition = each.value.who == "deploy" ? (<<-EOT
    (
      (
        !(ActionMatches{'Microsoft.Authorization/roleAssignments/write'})
      )
      OR
      (
        @Request[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {${each.value.role}}
        AND
        @Request[Microsoft.Authorization/roleAssignments:PrincipalType] ForAnyOfAnyValues:StringEqualsIgnoreCase {'ServicePrincipal'}
      )
    )
    AND
    (
      (
        !(ActionMatches{'Microsoft.Authorization/roleAssignments/delete'})
      )
      OR
      (
        @Resource[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {${each.value.role}}
        AND
        @Resource[Microsoft.Authorization/roleAssignments:PrincipalType] ForAnyOfAnyValues:StringEqualsIgnoreCase {'ServicePrincipal'}
      )
    )
  EOT
    ) : (<<-EOT
    (
      !(ActionMatches{'Microsoft.Authorization/roleAssignments/write'})
    )
    AND
    (
      (
        !(ActionMatches{'Microsoft.Authorization/roleAssignments/delete'})
      )
      OR
      (
        @Resource[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {${each.value.role}}
        AND
        @Resource[Microsoft.Authorization/roleAssignments:PrincipalType] ForAnyOfAnyValues:StringEqualsIgnoreCase {'ServicePrincipal'}
      )
    )
  EOT
  )
}

# --- Spending -----------------------------------------------------------------------------------

module "cost_guardrail" {
  source = "../../modules/cost-guardrail"

  budget_name             = "budget-${var.name_prefix}-${var.environment}"
  action_group_name       = "ag-${var.name_prefix}-cost"
  action_group_short_name = "${var.name_prefix}cost"
  resource_group_name     = azurerm_resource_group.bootstrap.name
  scope_id                = local.subscription_scope
  # Only SPA's groups: other projects in the subscription keep their own budgets.
  resource_group_names = [azurerm_resource_group.bootstrap.name, azurerm_resource_group.window.name]
  monthly_amount       = var.monthly_budget
  # The amount is the billing-currency equivalent of US$25, so whole percentages put the
  # alerts at US$15, 22.50 and 25 actual and US$30 forecast, with no rounding of their own.
  actual_cost_thresholds  = [60, 90, 100]
  forecast_cost_threshold = 120
  alert_email             = var.alert_email
  tags                    = local.tags
}

# Azure's daily anomaly detection on the subscription's cost. Its message is limited to 100
# characters, refused only on apply.
resource "azurerm_cost_anomaly_alert" "this" {
  name            = "${var.name_prefix}-cost-anomaly"
  display_name    = "${var.name_prefix} cost anomaly"
  subscription_id = local.subscription_scope
  email_subject   = "${var.name_prefix}: unusual Azure spending"
  email_addresses = [var.alert_email]
  message         = "Unusual spending on this subscription. Check cost analysis and the cost report."
}

# --- Operator -----------------------------------------------------------------------------------

# The owner applies this stack from a workstation and migrates its state, so needs the state
# containers.
resource "azurerm_role_assignment" "operator_state" {
  for_each = {
    state    = module.state.container_id
    operator = module.state.operator_container_id
  }

  scope                = each.value
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = var.operator_object_id
}
