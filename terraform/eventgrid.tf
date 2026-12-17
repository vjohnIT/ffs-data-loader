# A new .csv in incoming/ -> one message on the load-requests queue.
# The queue keeps the request safe if the Function is busy or restarting.

resource "azurerm_eventgrid_system_topic" "data" {
  name                = "evgt-${var.prefix}-data-${local.suffix}"
  resource_group_name = azurerm_resource_group.loader.name
  location            = var.location
  source_resource_id  = azurerm_storage_account.data.id
  topic_type          = "Microsoft.Storage.StorageAccounts"
  tags                = var.tags

  identity {
    type = "SystemAssigned"
  }
}

resource "azurerm_role_assignment" "eventgrid_to_queue" {
  scope                = azurerm_storage_queue.load_requests.id # this queue only, not every queue in the account
  role_definition_name = "Storage Queue Data Message Sender"
  principal_id         = azurerm_eventgrid_system_topic.data.identity[0].principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_eventgrid_system_topic_event_subscription" "new_file" {
  name                  = "new-provider-file"
  system_topic          = azurerm_eventgrid_system_topic.data.name
  resource_group_name   = azurerm_resource_group.loader.name
  event_delivery_schema = "EventGridSchema"
  included_event_types  = ["Microsoft.Storage.BlobCreated"]

  subject_filter {
    subject_begins_with = "/blobServices/default/containers/incoming/"
    subject_ends_with   = ".csv"
    case_sensitive      = false
  }

  delivery_identity {
    type = "SystemAssigned"
  }

  storage_queue_endpoint {
    storage_account_id                    = azurerm_storage_account.data.id
    queue_name                            = azurerm_storage_queue.load_requests.name
    queue_message_time_to_live_in_seconds = 604800
  }

  retry_policy {
    max_delivery_attempts = 30
    event_time_to_live    = 1440
  }

  depends_on = [azurerm_role_assignment.eventgrid_to_queue]
}
