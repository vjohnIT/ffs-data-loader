# The loader's access to each target Cosmos DB account (created by the app repo).
#
# The accounts are referenced by name, not with the azurerm_cosmosdb_account data source: that data source reads the
# account keys (ListKeys) and stores them in the Terraform state and in every saved plan.

locals {
  cosmos_targets = {
    for t in var.targets : t.name => {
      name                = t.cosmos_account_name
      resource_group_name = t.resource_group_name
      id                  = "/subscriptions/${var.subscription_id}/resourceGroups/${t.resource_group_name}/providers/Microsoft.DocumentDB/databaseAccounts/${t.cosmos_account_name}"
      endpoint            = "https://${t.cosmos_account_name}.documents.azure.com:443/"
    }
  }
}

# Data plane: read and write documents (built-in "Cosmos DB Built-in Data Contributor") in the account.
# Scoped to the account, not to /dbs/ffs: Cosmos refuses a role assignment on a database that doesn't exist yet,
# and the loader creates 'ffs' on its first load, so a database scope fails every deploy before that load.
# The loader only ever writes to the 'ffs' database.
resource "azurerm_cosmosdb_sql_role_assignment" "loader_write" {
  for_each            = local.cosmos_targets
  resource_group_name = each.value.resource_group_name
  account_name        = each.value.name
  role_definition_id  = "${each.value.id}/sqlRoleDefinitions/00000000-0000-0000-0000-000000000002"
  principal_id        = azurerm_user_assigned_identity.loader.principal_id
  scope               = each.value.id
}

# Management plane: create and delete the versioned containers (providers_YYYYMMDD, places_YYYYMMDD).
# "Cosmos DB Operator" manages databases and containers but, unlike "DocumentDB Account Contributor", cannot read or
# regenerate account keys or connection strings, or change Cosmos data-plane role assignments.
resource "azurerm_role_assignment" "loader_manage_containers" {
  for_each             = local.cosmos_targets
  scope                = each.value.id
  role_definition_name = "Cosmos DB Operator"
  principal_id         = azurerm_user_assigned_identity.loader.principal_id
  principal_type       = "ServicePrincipal"
}
