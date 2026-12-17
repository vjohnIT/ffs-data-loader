# Trigger Function (Python 3.11, Flex Consumption): reads the queue and starts a job run, in seconds.
# The code is deployed by the pipeline (Azure/functions-action), not by Terraform.

resource "azurerm_service_plan" "trigger" {
  name                = "plan-${var.prefix}-loader-${local.suffix}"
  resource_group_name = azurerm_resource_group.loader.name
  location            = local.function_location
  os_type             = "Linux"
  sku_name            = "FC1"
  tags                = var.tags
}

resource "azurerm_function_app_flex_consumption" "trigger" {
  name                = "func-${var.prefix}-loader-${local.suffix}"
  resource_group_name = azurerm_resource_group.loader.name
  location            = local.function_location
  service_plan_id     = azurerm_service_plan.trigger.id

  storage_container_type            = "blobContainer"
  storage_container_endpoint        = "${azurerm_storage_account.data.primary_blob_endpoint}app-package"
  storage_authentication_type       = "UserAssignedIdentity"
  storage_user_assigned_identity_id = azurerm_user_assigned_identity.trigger.id

  runtime_name           = "python"
  runtime_version        = "3.13"
  maximum_instance_count = 40
  instance_memory_in_mb  = 2048
  https_only             = true
  tags                   = var.tags

  # Code is deployed by the pipeline with its Entra ID sign-in; no publishing user name and password
  webdeploy_publish_basic_authentication_enabled = false

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.trigger.id]
  }

  site_config {
    minimum_tls_version                    = "1.2"
    application_insights_connection_string = azurerm_application_insights.loader.connection_string
  }

  app_settings = {
    AzureWebJobsStorage__accountName = azurerm_storage_account.data.name
    AzureWebJobsStorage__credential  = "managedidentity"
    AzureWebJobsStorage__clientId    = azurerm_user_assigned_identity.trigger.client_id
    LoadStorage__queueServiceUri     = azurerm_storage_account.data.primary_queue_endpoint
    LoadStorage__credential          = "managedidentity"
    LoadStorage__clientId            = azurerm_user_assigned_identity.trigger.client_id
    AZURE_CLIENT_ID                  = azurerm_user_assigned_identity.trigger.client_id
    AZURE_SUBSCRIPTION_ID            = var.subscription_id
    LOADER_JOB_NAME                  = azurerm_container_app_job.loader.name
    LOADER_JOB_RESOURCE_GROUP        = azurerm_resource_group.loader.name
    SOURCE_STORAGE_ACCOUNT_ID        = azurerm_storage_account.data.id # only events from this account start a load
  }

  depends_on = [
    azurerm_role_assignment.trigger_storage,
    azurerm_role_assignment.trigger_starts_job,
    azurerm_storage_container.folders,
  ]
}
