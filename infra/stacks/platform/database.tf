# PostgreSQL 16, Entra-only. The window's data lives in the checkpoint, not here: this server
# is created and destroyed with the window.
# tflint-ignore: azurerm_resources_missing_prevent_destroy
resource "azurerm_postgresql_flexible_server" "this" {
  name                = "psql-${var.name_prefix}-${var.environment}-${random_string.suffix.result}"
  resource_group_name = data.azurerm_resource_group.window.name
  location            = local.location
  version             = "16"
  sku_name            = "B_Standard_B1ms"

  storage_mb                    = 32768
  auto_grow_enabled             = false
  backup_retention_days         = 7
  geo_redundant_backup_enabled  = false
  public_network_access_enabled = true

  authentication {
    active_directory_auth_enabled = true
    password_auth_enabled         = false
    tenant_id                     = data.azurerm_client_config.current.tenant_id
  }

  tags = local.tags

  lifecycle {
    # Zone is chosen by Azure at creation; a later plan mustn't try to move it.
    ignore_changes = [zone]
  }
}

# The deploy identity is the Entra administrator: it provisions the project roles. Every other
# identity signs in as its own project role.
resource "azurerm_postgresql_flexible_server_active_directory_administrator" "deploy" {
  server_name         = azurerm_postgresql_flexible_server.this.name
  resource_group_name = data.azurerm_resource_group.window.name
  tenant_id           = data.azurerm_client_config.current.tenant_id
  object_id           = var.deploy_principal_id
  principal_name      = var.deploy_principal_name
  principal_type      = "ServicePrincipal"
}

resource "azurerm_postgresql_flexible_server_database" "spa" {
  name      = var.database_name
  server_id = azurerm_postgresql_flexible_server.this.id
  charset   = "UTF8"
  collation = "en_US.utf8"
}

# Container Apps on the Consumption plan have no fixed outbound address, so Azure services are
# allowed (an owner-accepted limitation, docs/deployment.md section 3; whether the workflow
# runners get through is tested in the window); every login still needs its own Entra token
# and a project role, and nothing authenticates by password.
resource "azurerm_postgresql_flexible_server_firewall_rule" "azure_services" {
  name             = "allow-azure-services"
  server_id        = azurerm_postgresql_flexible_server.this.id
  start_ip_address = "0.0.0.0"
  end_ip_address   = "0.0.0.0"
}

# GitHub-hosted runners don't reliably count as Azure services (2 of 4 connections timed out in
# the first window), and about 14 workflow steps need the database. Owner decision: any address
# may connect; the gate is authentication, since every login needs an Entra token for its own
# mapped role and no password exists. Destroyed with the window.
resource "azurerm_postgresql_flexible_server_firewall_rule" "runners" {
  name             = "allow-any-entra-only"
  server_id        = azurerm_postgresql_flexible_server.this.id
  start_ip_address = "0.0.0.0"
  end_ip_address   = "255.255.255.255"
}

resource "azurerm_monitor_action_group" "window" {
  name                = "ag-${var.name_prefix}-${var.environment}"
  resource_group_name = data.azurerm_resource_group.window.name
  short_name          = "${var.name_prefix}win"

  email_receiver {
    name                    = "owner"
    email_address           = var.alert_email
    use_common_alert_schema = true
  }

  tags = local.tags
}

# Auto-grow is off, so a filling disk is the owner's decision before it's an outage.
resource "azurerm_monitor_metric_alert" "database_storage" {
  name                = "alert-${var.name_prefix}-psql-storage"
  resource_group_name = data.azurerm_resource_group.window.name
  scopes              = [azurerm_postgresql_flexible_server.this.id]
  description         = "Database storage above 60%."
  severity            = 2
  frequency           = "PT15M"
  window_size         = "PT1H"

  criteria {
    metric_namespace = "Microsoft.DBforPostgreSQL/flexibleServers"
    metric_name      = "storage_percent"
    aggregation      = "Maximum"
    operator         = "GreaterThan"
    threshold        = 60
  }

  action {
    action_group_id = azurerm_monitor_action_group.window.id
  }

  tags = local.tags
}
