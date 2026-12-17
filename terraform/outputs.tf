output "resource_group" {
  value = azurerm_resource_group.loader.name
}

output "storage_account" {
  description = "Upload files to its incoming container"
  value       = azurerm_storage_account.data.name
}

output "acr_name" {
  value = azurerm_container_registry.loader.name
}

output "loader_job" {
  value = azurerm_container_app_job.loader.name
}

output "trigger_function" {
  value = azurerm_function_app_flex_consumption.trigger.name
}

output "loader_principal_id" {
  value = azurerm_user_assigned_identity.loader.principal_id
}

output "trigger_principal_id" {
  value = azurerm_user_assigned_identity.trigger.principal_id
}

output "upload_command" {
  value = "az storage blob upload --auth-mode login --account-name ${azurerm_storage_account.data.name} -c incoming -f <medi-cal-ffs-provider-listing_MM_DD_YY.csv>"
}

# Used by scripts/setup-github.sh to give the pipeline the same inputs as your local run
output "pipeline_inputs" {
  value = {
    targets                  = jsonencode(var.targets)
    data_uploader_object_ids = jsonencode(var.data_uploader_object_ids)
    location                 = var.location
    function_location        = local.function_location
  }
}
