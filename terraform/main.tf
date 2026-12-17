# Data loader:  CSV -> Storage -> Event Grid -> queue -> trigger Function -> Container Apps Job -> Cosmos DB
#
#   main.tf      resource group, identity, storage account (incoming/processed/failed), queue, upload access
#   eventgrid.tf new .csv in incoming/ -> message on the load-requests queue
#   function.tf  trigger Function (Python, Flex Consumption): reads the queue, starts a job run
#   job.tf       registry, Container Apps environment and Job (Python): loads staging, then prod
#   cosmos.tf    the loader's access to each target Cosmos DB account
#   monitoring.tf Log Analytics + Application Insights

resource "random_string" "suffix" {
  length  = 5
  upper   = false
  special = false
}

locals {
  suffix            = random_string.suffix.result
  function_location = coalesce(var.function_location, var.location)
}

resource "azurerm_resource_group" "loader" {
  name     = "rg-${var.prefix}-loader"
  location = var.location
  tags     = var.tags
}

# Two identities, each with only what it needs:
#   loader  (the Job):      read/move uploaded files, pull its image, write Cosmos
#   trigger (the Function): its own host storage (code package, queue, bookkeeping) and starting runs of the Job
resource "azurerm_user_assigned_identity" "loader" {
  name                = "id-${var.prefix}-loader-${local.suffix}"
  resource_group_name = azurerm_resource_group.loader.name
  location            = var.location
  tags                = var.tags
}

resource "azurerm_user_assigned_identity" "trigger" {
  name                = "id-${var.prefix}-trigger-${local.suffix}"
  resource_group_name = azurerm_resource_group.loader.name
  location            = var.location
  tags                = var.tags
}

# ---------------------------------------------------------------- storage: where files are dropped
resource "azurerm_storage_account" "data" {
  name                             = "st${var.prefix}data${local.suffix}"
  resource_group_name              = azurerm_resource_group.loader.name
  location                         = var.location
  account_tier                     = "Standard"
  account_replication_type         = "LRS"
  account_kind                     = "StorageV2"
  min_tls_version                  = "TLS1_2"
  https_traffic_only_enabled       = true
  allow_nested_items_to_be_public  = false
  shared_access_key_enabled        = false # Microsoft Entra ID only
  default_to_oauth_authentication  = true
  local_user_enabled               = false # no SFTP/local users
  cross_tenant_replication_enabled = false
  allowed_copy_scope               = "AAD" # copies only to and from accounts in this tenant
  tags                             = var.tags

  blob_properties {
    versioning_enabled = true # every uploaded file is kept, even if the same name is uploaded again
    delete_retention_policy {
      days = 30
    }
    container_delete_retention_policy {
      days = 30
    }
  }
}

resource "azurerm_storage_container" "folders" {
  for_each              = toset(["incoming", "processed", "failed", "app-package"]) # app-package: Function code
  name                  = each.key
  storage_account_id    = azurerm_storage_account.data.id
  container_access_type = "private"
}

resource "azurerm_storage_queue" "load_requests" {
  name               = "load-requests"
  storage_account_id = azurerm_storage_account.data.id
}

# The Job: read and delete files in incoming/, write them and their reports to processed/ and failed/.
resource "azurerm_role_assignment" "loader_files" {
  for_each             = toset(["incoming", "processed", "failed"])
  scope                = azurerm_storage_container.folders[each.key].id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = azurerm_user_assigned_identity.loader.principal_id
  principal_type       = "ServicePrincipal"
}

# The Function: Blob Data Owner is what Microsoft documents for identity-based host storage and the Flex
# deployment package. Queue Data Contributor: read load-requests. Table Data Contributor: host bookkeeping.
resource "azurerm_role_assignment" "trigger_storage" {
  for_each = toset([
    "Storage Blob Data Owner",
    "Storage Queue Data Contributor",
    "Storage Table Data Contributor",
  ])
  scope                = azurerm_storage_account.data.id
  role_definition_name = each.key
  principal_id         = azurerm_user_assigned_identity.trigger.principal_id
  principal_type       = "ServicePrincipal"
}

# Uploaders may write only to incoming/ and read the outcome in processed/ and failed/. Account-wide write would
# also let them replace the trigger Function's code package in app-package/, which runs as the loader identity.
resource "azurerm_role_assignment" "uploaders" {
  for_each             = toset(var.data_uploader_object_ids)
  scope                = azurerm_storage_container.folders["incoming"].id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = each.key
}

resource "azurerm_role_assignment" "uploaders_read_results" {
  for_each = {
    for pair in setproduct(var.data_uploader_object_ids, ["processed", "failed"]) : "${pair[0]}/${pair[1]}" => pair
  }
  scope                = azurerm_storage_container.folders[each.value[1]].id
  role_definition_name = "Storage Blob Data Reader"
  principal_id         = each.value[0]
}
