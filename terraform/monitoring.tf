resource "azurerm_log_analytics_workspace" "loader" {
  name                = "log-${var.prefix}-loader-${local.suffix}"
  resource_group_name = azurerm_resource_group.loader.name
  location            = var.location
  sku                 = "PerGB2018"
  retention_in_days   = 30
  tags                = var.tags
}

resource "azurerm_application_insights" "loader" {
  name                = "appi-${var.prefix}-loader-${local.suffix}"
  resource_group_name = azurerm_resource_group.loader.name
  location            = var.location
  workspace_id        = azurerm_log_analytics_workspace.loader.id
  application_type    = "web"
  tags                = var.tags
}

# Who read, wrote or deleted files and queue messages in the data storage account (audit trail)
resource "azurerm_monitor_diagnostic_setting" "storage" {
  for_each                   = toset(["blobServices", "queueServices"])
  name                       = "audit-to-log-analytics"
  target_resource_id         = "${azurerm_storage_account.data.id}/${each.key}/default"
  log_analytics_workspace_id = azurerm_log_analytics_workspace.loader.id

  enabled_log {
    category = "StorageRead"
  }
  enabled_log {
    category = "StorageWrite"
  }
  enabled_log {
    category = "StorageDelete"
  }
}

# Function host logs alongside Application Insights
resource "azurerm_monitor_diagnostic_setting" "trigger" {
  name                       = "logs-to-log-analytics"
  target_resource_id         = azurerm_function_app_flex_consumption.trigger.id
  log_analytics_workspace_id = azurerm_log_analytics_workspace.loader.id

  enabled_log {
    category = "FunctionAppLogs"
  }
}
