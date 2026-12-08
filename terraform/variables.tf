variable "subscription_id" {
  description = "Azure subscription to deploy into"
  type        = string
}

variable "location" {
  description = "Azure region for the loader"
  type        = string
  default     = "eastus2"
}

variable "function_location" {
  description = "Region for the trigger Function. Flex Consumption is not offered in every region. Defaults to location."
  type        = string
  default     = null
}

variable "prefix" {
  description = "Short lowercase name used in every resource name"
  type        = string
  default     = "ffs"

  validation {
    condition     = can(regex("^[a-z][a-z0-9]{1,7}$", var.prefix))
    error_message = "prefix must be 2-8 lowercase letters or digits, starting with a letter."
  }
}

variable "targets" {
  description = <<-EOT
    Cosmos DB accounts to load, in order. Each file is loaded into the first; the next is loaded only if the
    previous succeeded (staging, then prod). The accounts must already exist (the app repo creates them) and use
    Microsoft Entra ID auth. The loader creates the 'ffs' database, 'meta' and the versioned containers if missing.
  EOT
  type = list(object({
    name                = string # staging | prod  (becomes STAGING_* / PROD_* settings)
    cosmos_account_name = string
    resource_group_name = string
  }))

  validation {
    condition     = length(var.targets) > 0 && length(distinct([for t in var.targets : t.name])) == length(var.targets)
    error_message = "Give at least one target, each with a different name."
  }
}

variable "data_uploader_object_ids" {
  description = "Entra object ids of people allowed to upload files (az ad signed-in-user show --query id -o tsv)"
  type        = list(string)
  default     = []
}

variable "max_change" {
  description = "Refuse a file whose provider count changed more than this share from the live version"
  type        = number
  default     = 0.30
}

variable "job_timeout_seconds" {
  description = "Longest a loader job run may take"
  type        = number
  default     = 7200
}

variable "tags" {
  type    = map(string)
  default = { app = "ffs-doctor-finder", part = "data-loader", managed_by = "terraform" }
}
