# The Container Apps Job does the load (no Function time limit). One run per uploaded file.

resource "azurerm_container_registry" "loader" {
  name                = "acr${var.prefix}ldr${local.suffix}"
  resource_group_name = azurerm_resource_group.loader.name
  location            = var.location
  sku                 = "Basic"
  admin_enabled       = false # pulls use the managed identity, pushes use GitHub OIDC
  tags                = var.tags
}

resource "azurerm_role_assignment" "loader_pull" {
  scope                = azurerm_container_registry.loader.id
  role_definition_name = "AcrPull"
  principal_id         = azurerm_user_assigned_identity.loader.principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_container_app_environment" "loader" {
  name                       = "cae-${var.prefix}-loader-${local.suffix}"
  resource_group_name        = azurerm_resource_group.loader.name
  location                   = var.location
  log_analytics_workspace_id = azurerm_log_analytics_workspace.loader.id
  tags                       = var.tags
}

locals {
  # STAGING_COSMOS_ACCOUNT, STAGING_COSMOS_ENDPOINT, STAGING_RESOURCE_GROUP, PROD_..., in target order
  target_env = merge([
    for t in var.targets : {
      "${upper(t.name)}_COSMOS_ACCOUNT"  = t.cosmos_account_name
      "${upper(t.name)}_COSMOS_ENDPOINT" = data.azurerm_cosmosdb_account.target[t.name].endpoint
      "${upper(t.name)}_RESOURCE_GROUP"  = t.resource_group_name
    }
  ]...)

  job_env = merge(local.target_env, {
    STORAGE_BLOB_URI      = azurerm_storage_account.data.primary_blob_endpoint
    AZURE_CLIENT_ID       = azurerm_user_assigned_identity.loader.client_id
    AZURE_SUBSCRIPTION_ID = var.subscription_id
    TARGET_ENVS           = join(",", [for t in var.targets : t.name])
    MAX_CHANGE            = tostring(var.max_change)
  })
}

resource "azurerm_container_app_job" "loader" {
  name                         = "caj-${var.prefix}-loader"
  resource_group_name          = azurerm_resource_group.loader.name
  location                     = var.location
  container_app_environment_id = azurerm_container_app_environment.loader.id
  replica_timeout_in_seconds   = var.job_timeout_seconds
  replica_retry_limit          = 1 # one automatic retry for network-type failures
  tags                         = var.tags

  manual_trigger_config {
    parallelism              = 1
    replica_completion_count = 1
  }

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.loader.id]
  }

  registry {
    server   = azurerm_container_registry.loader.login_server
    identity = azurerm_user_assigned_identity.loader.id
  }

  template {
    container {
      name   = "loader"
      image  = "mcr.microsoft.com/k8se/quickstart-jobs:latest" # placeholder; CI sets the real image
      cpu    = 1.0
      memory = "2Gi"

      dynamic "env" {
        for_each = local.job_env
        content {
          name  = env.key
          value = env.value
        }
      }
    }
  }

  lifecycle {
    # The image is released by the pipeline (az containerapp job update), not by Terraform.
    ignore_changes = [template[0].container[0].image]
  }

  depends_on = [azurerm_role_assignment.loader_pull]
}

# The trigger Function (same identity) may read and start runs of this job, and nothing else: "Contributor" here
# would also let it change the job's image or settings.
resource "azurerm_role_definition" "job_starter" {
  name        = "ffs-${var.prefix}-loader-job-starter-${local.suffix}"
  scope       = azurerm_resource_group.loader.id
  description = "Read the FFS loader Container Apps Job and start executions of it."

  permissions {
    actions = [
      "Microsoft.App/jobs/read",
      "Microsoft.App/jobs/start/action",
      "Microsoft.App/jobs/executions/read",
      "Microsoft.App/locations/containerappsjobOperationResults/read",
      "Microsoft.App/locations/containerappsjobOperationStatuses/read",
    ]
  }

  assignable_scopes = [azurerm_resource_group.loader.id]
}

resource "azurerm_role_assignment" "loader_starts_job" {
  scope              = azurerm_container_app_job.loader.id
  role_definition_id = azurerm_role_definition.job_starter.role_definition_resource_id
  principal_id       = azurerm_user_assigned_identity.loader.principal_id
  principal_type     = "ServicePrincipal"
}
