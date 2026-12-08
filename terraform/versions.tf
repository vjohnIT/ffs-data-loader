terraform {
  required_version = ">= 1.9"

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 4.30" # 4.x: azurerm_function_app_flex_consumption, storage_account_id on containers/queues
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }

  # State lives in an Azure storage account created by scripts/bootstrap-state.sh.
  # terraform init -backend-config=backend.hcl   (the script writes backend.hcl)
  backend "azurerm" {}
}

provider "azurerm" {
  features {}
  subscription_id     = var.subscription_id
  storage_use_azuread = true # the storage account has shared-key access turned off
}
