# The loader's access to each target Cosmos DB account (created by the app repo).

data "azurerm_cosmosdb_account" "target" {
  for_each            = { for t in var.targets : t.name => t }
  name                = each.value.cosmos_account_name
  resource_group_name = each.value.resource_group_name
}

# Data plane: read and write documents (built-in "Cosmos DB Built-in Data Contributor")
resource "azurerm_cosmosdb_sql_role_assignment" "loader_write" {
  for_each            = data.azurerm_cosmosdb_account.target
  resource_group_name = each.value.resource_group_name
  account_name        = each.value.name
  role_definition_id  = "${each.value.id}/sqlRoleDefinitions/00000000-0000-0000-0000-000000000002"
  principal_id        = azurerm_user_assigned_identity.loader.principal_id
  scope               = each.value.id
}

# Management plane: create and delete the versioned containers (providers_YYYYMMDD, places_YYYYMMDD)
resource "azurerm_role_assignment" "loader_manage_containers" {
  for_each             = data.azurerm_cosmosdb_account.target
  scope                = each.value.id
  role_definition_name = "DocumentDB Account Contributor"
  principal_id         = azurerm_user_assigned_identity.loader.principal_id
  principal_type       = "ServicePrincipal"
}
