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
