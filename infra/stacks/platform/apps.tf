# Consumption only: no workload profiles, no virtual network, no private endpoints, no
# maintenance configuration. Enforced by the apps' precondition below.
resource "azurerm_container_app_environment" "this" {
  name                       = "cae-${var.name_prefix}-${var.environment}"
  resource_group_name        = data.azurerm_resource_group.window.name
  location                   = local.location
  logs_destination           = "log-analytics"
  log_analytics_workspace_id = azurerm_log_analytics_workspace.this.id
  tags                       = local.tags

  # Azure gives every new environment this built-in profile; undeclared, it would show as drift.
  workload_profile {
    name                  = "Consumption"
    workload_profile_type = "Consumption"
  }
}

locals {
  # Apps and jobs exist only once the tested image has been imported; they run only that digest.
  with_image = var.image_digest != null
  image      = local.with_image ? "${azurerm_container_registry.this.login_server}/${var.image_repository}@${var.image_digest}" : null

  database_host = azurerm_postgresql_flexible_server.this.fqdn

  common_env = {
    SPA_DATABASE_AUTH     = "entra-mi"
    SPA_WINDOW_STATE      = "database"
    SPA_QUEUE_ACCOUNT_URL = azurerm_storage_account.window.primary_queue_endpoint
    SPA_QUEUE_WORK        = var.queue_work
  }

  # The ledger settings, for the worker identity's jobs only (consume, the daily job's
  # reconciler and the campaign); empty without a ledger.
  ledger_env = var.ledger == null ? {} : {
    SPA_LEDGER_TABLE_ENDPOINT         = var.ledger.table_endpoint
    SPA_LEDGER_TABLE_NAME             = var.ledger.table_name
    SPA_LEDGER_SNAPSHOT_CONTAINER_URL = var.ledger.snapshot_container_url
    SPA_LEDGER_OWNER_OBJECT_ID        = var.ledger.owner_object_id
    SPA_LEDGER_AUTH                   = "entra-mi"
    SPA_LEDGER_AZURE_CLIENT_ID        = azurerm_user_assigned_identity.runtime["worker"].client_id
  }

  # The live AI settings, for consume alone; empty (fake) unless ai_mode is azure.
  ai_env = var.ai_mode != "azure" || !var.ai_control_plane ? {} : {
    SPA_AI_MODE                 = "azure"
    SPA_AI_OPENAI_ENDPOINT      = azurerm_cognitive_account.ai["openai"].endpoint
    SPA_AI_SAFETY_ENDPOINT      = azurerm_cognitive_account.ai["safety"].endpoint
    SPA_AI_LANGUAGE_ENDPOINT    = azurerm_cognitive_account.ai["language"].endpoint
    SPA_AI_CHAT_DEPLOYMENT      = azurerm_cognitive_deployment.chat[0].name
    SPA_AI_EMBEDDING_DEPLOYMENT = azurerm_cognitive_deployment.embeddings[0].name
    SPA_AI_AZURE_CLIENT_ID      = azurerm_user_assigned_identity.runtime["worker"].client_id
    SPA_AGENT_PROMPT            = var.agent_prompt
  }

  jobs = {
    worker = {
      identity = "worker"
      # Each execution drains the queue, then exits; the scaler starts another when work waits.
      command  = ["python", "-m", "spa.jobs", "consume", "--drain"]
      trigger  = "event"
      schedule = null
      timeout  = 300
    }
    maintenance = {
      identity = "maintenance"
      command  = ["python", "-m", "spa.jobs", "dispatch"]
      trigger  = "schedule"
      schedule = var.sweep_schedule
      # The cost register's sweep bound. Start-up (image, Python, Entra, database) takes most
      # of a run; 60 s left too little margin and stopped finished runs.
      timeout = 120
    }
    daily = {
      identity = "worker"
      command  = ["python", "-m", "spa.jobs", "prune"]
      trigger  = "schedule"
      schedule = var.daily_schedule
      timeout  = 300
    }
    # The hosted run (hosted-run campaign): synthetic months for two test tenants through
    # the whole pipeline. A fixed command, started by hand.
    campaign = {
      identity = "worker"
      command  = ["python", "-m", "spa.jobs", "campaign"]
      trigger  = "manual"
      schedule = null
      timeout  = 3600
    }
    # The one-time qualification (agent-check): the agent's read path on the deployed
    # database. A fixed command, started by hand; it refuses until the subject is set.
    agent-check = {
      identity = "worker"
      command  = ["python", "-m", "spa.jobs", "agent-check"]
      trigger  = "manual"
      schedule = null
      timeout  = 120
    }
    # The window start's one controlled run: the republish sweep in startup mode. A fixed
    # command, so nothing is overridden when it is started.
    startup = {
      identity = "maintenance"
      command  = ["python", "-m", "spa.jobs", "dispatch", "--startup"]
      trigger  = "manual"
      schedule = null
      timeout  = 300
    }
  }
}

resource "azurerm_container_app" "api" {
  count = local.with_image ? 1 : 0

  name                         = "ca-${var.name_prefix}-api"
  resource_group_name          = data.azurerm_resource_group.window.name
  container_app_environment_id = azurerm_container_app_environment.this.id
  revision_mode                = "Single"
  tags                         = local.tags

  lifecycle {
    # Anything but Consumption bills while idle; no app is created or activated on one.
    precondition {
      condition = (
        alltrue([for p in azurerm_container_app_environment.this.workload_profile : p.workload_profile_type == "Consumption"])
        # Azure reports no subnet as "", not null.
        && try(length(azurerm_container_app_environment.this.infrastructure_subnet_id), 0) == 0
        && azurerm_container_app_environment.this.internal_load_balancer_enabled != true
      )
      error_message = "The Container Apps environment must be Consumption-only: no dedicated workload profile, subnet or internal load balancer."
    }
  }

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.runtime["api"].id]
  }

  registry {
    server   = azurerm_container_registry.this.login_server
    identity = azurerm_user_assigned_identity.runtime["api"].id
  }

  secret {
    name                = "pseudonym-key"
    identity            = azurerm_user_assigned_identity.runtime["api"].id
    key_vault_secret_id = "${azurerm_key_vault.this.vault_uri}secrets/${var.pseudonym_secret_name}"
  }

  secret {
    name                = "envelope-key"
    identity            = azurerm_user_assigned_identity.runtime["api"].id
    key_vault_secret_id = "${azurerm_key_vault.this.vault_uri}secrets/${var.envelope_secret_name}"
  }

  # Entra sign-in protects every route but the health checks.
  ingress {
    external_enabled = true
    target_port      = 8000
    transport        = "http"

    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  template {
    # Without ingress there is no scale trigger, so it stays at zero until activation; its
    # login is fenced until after OPEN in any case.
    min_replicas = 0
    max_replicas = 1

    container {
      name   = "api"
      image  = local.image
      cpu    = 0.25
      memory = "0.5Gi"

      dynamic "env" {
        for_each = merge(local.common_env, {
          SPA_DATABASE_URL          = "postgresql+asyncpg://spa_app@${local.database_host}:5432/${var.database_name}"
          SPA_AZURE_CLIENT_ID       = azurerm_user_assigned_identity.runtime["api"].client_id
          SPA_ENTRA_API_CLIENT_ID   = var.entra_api_client_id
          SPA_ENTRA_SPA_CLIENT_ID   = var.entra_spa_client_id
          SPA_ENTRA_ALLOWED_TENANTS = var.entra_allowed_tenants
        })
        content {
          name  = env.key
          value = env.value
        }
      }

      env {
        name        = "SPA_PSEUDONYM_KEY"
        secret_name = "pseudonym-key"
      }

      env {
        name        = "SPA_ENVELOPE_KEY"
        secret_name = "envelope-key"
      }
    }
  }
}

resource "azurerm_container_app_job" "this" {
  for_each = { for name, job in local.jobs : name => job if local.with_image }

  lifecycle {
    # Live AI is never quietly dropped or unmetered: it needs the AI accounts and the ledger.
    precondition {
      condition     = var.ai_mode != "azure" || (var.ai_control_plane && var.ledger != null)
      error_message = "ai_mode azure needs ai_control_plane and the ledger."
    }
  }

  name                         = "caj-${var.name_prefix}-${each.key}"
  resource_group_name          = data.azurerm_resource_group.window.name
  location                     = local.location
  container_app_environment_id = azurerm_container_app_environment.this.id
  replica_timeout_in_seconds   = each.value.timeout
  replica_retry_limit          = 0
  tags                         = local.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.runtime[each.value.identity].id]
  }

  registry {
    server   = azurerm_container_registry.this.login_server
    identity = azurerm_user_assigned_identity.runtime[each.value.identity].id
  }

  secret {
    name                = "envelope-key"
    identity            = azurerm_user_assigned_identity.runtime[each.value.identity].id
    key_vault_secret_id = "${azurerm_key_vault.this.vault_uri}secrets/${var.envelope_secret_name}"
  }

  # Screening's Companies House key, the same way, for worker jobs only once it is named.
  dynamic "secret" {
    for_each = var.companies_house_secret_name != null && each.value.identity == "worker" ? [1] : []
    content {
      name                = "companies-house-key"
      identity            = azurerm_user_assigned_identity.runtime[each.value.identity].id
      key_vault_secret_id = "${azurerm_key_vault.this.vault_uri}secrets/${var.companies_house_secret_name}"
    }
  }

  dynamic "manual_trigger_config" {
    for_each = each.value.trigger == "manual" ? [1] : []
    content {
      parallelism              = 1
      replica_completion_count = 1
    }
  }

  dynamic "schedule_trigger_config" {
    for_each = each.value.trigger == "schedule" ? [1] : []
    content {
      cron_expression          = each.value.schedule
      parallelism              = 1
      replica_completion_count = 1
    }
  }

  dynamic "event_trigger_config" {
    for_each = each.value.trigger == "event" ? [1] : []
    content {
      parallelism              = 1
      replica_completion_count = 1

      scale {
        min_executions              = 0
        max_executions              = 1
        polling_interval_in_seconds = 30

        rules {
          name             = "work-queue"
          custom_rule_type = "azure-queue"
          metadata = {
            accountName = azurerm_storage_account.window.name
            queueName   = var.queue_work
            queueLength = "1"
            # The worker may peek but not read the queue's properties, which the default count
            # needs. A peek sees at most 32 messages, so the worker drains (spa.jobs).
            queueLengthStrategy = "visibleonly"
          }
          identity_id = azurerm_user_assigned_identity.runtime[each.value.identity].id
        }
      }
    }
  }

  template {
    container {
      name    = each.key
      image   = local.image
      command = each.value.command
      cpu     = 0.25
      memory  = "0.5Gi"

      dynamic "env" {
        for_each = merge(local.common_env, {
          SPA_DATABASE_URL    = "postgresql+asyncpg://${local.runtime[each.value.identity].role}@${local.database_host}:5432/${var.database_name}"
          SPA_AZURE_CLIENT_ID = azurerm_user_assigned_identity.runtime[each.value.identity].client_id
          SPA_QUEUE_POISON    = var.queue_poison
          },
          # agent-check runs as the worker but reads only: no ledger and no AI, ever.
          each.value.identity == "worker" && each.key != "agent-check" ? local.ledger_env : {},
          each.key == "worker" ? local.ai_env : {},
          each.key == "agent-check" && var.agent_check_subject != null ? { SPA_AGENT_CHECK_SUBJECT = var.agent_check_subject } : {},
        )
        content {
          name  = env.key
          value = env.value
        }
      }

      env {
        name        = "SPA_ENVELOPE_KEY"
        secret_name = "envelope-key"
      }

      dynamic "env" {
        for_each = var.companies_house_secret_name != null && each.value.identity == "worker" ? [1] : []
        content {
          name        = "COMPANIES_HOUSE_API_KEY"
          secret_name = "companies-house-key"
        }
      }
    }
  }
}

# A managed identity signs in only from inside Azure, so the proof that a fenced runtime login is
# refused runs here: one fixed job per identity, its own role, nothing overridden at start.
resource "azurerm_container_app_job" "probe" {
  for_each = { for name, runtime in local.runtime : name => runtime if local.with_image }

  name                         = "caj-${var.name_prefix}-probe-${each.key}"
  resource_group_name          = data.azurerm_resource_group.window.name
  location                     = local.location
  container_app_environment_id = azurerm_container_app_environment.this.id
  replica_timeout_in_seconds   = 120
  replica_retry_limit          = 0
  tags                         = local.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.runtime[each.key].id]
  }

  registry {
    server   = azurerm_container_registry.this.login_server
    identity = azurerm_user_assigned_identity.runtime[each.key].id
  }

  manual_trigger_config {
    parallelism              = 1
    replica_completion_count = 1
  }

  template {
    container {
      name    = "probe"
      image   = local.image
      command = ["python", "-m", "spa.db.window", "probe-login"]
      cpu     = 0.25
      memory  = "0.5Gi"

      env {
        name  = "SPA_DATABASE_URL"
        value = "postgresql+asyncpg://${each.value.role}@${local.database_host}:5432/${var.database_name}"
      }
      env {
        name  = "SPA_DATABASE_AUTH"
        value = "entra-mi"
      }
      env {
        name  = "SPA_AZURE_CLIENT_ID"
        value = azurerm_user_assigned_identity.runtime[each.key].client_id
      }
    }
  }
}
