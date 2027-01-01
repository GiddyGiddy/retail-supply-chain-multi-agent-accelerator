terraform {
  required_version = ">= 1.6.0"

  # Remote state with locking; the values are per deployment, in backend.hcl.
  backend "azurerm" {}

  required_providers {
    # 4.56 is the first that changes a Cognitive account's kind without replacing it.
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 4.56"
    }
    time = {
      source  = "hashicorp/time"
      version = "~> 0.12"
    }
  }
}

provider "azurerm" {
  features {
    key_vault {
      # The vault also holds secrets of another project; a deleted vault must stay recoverable.
      purge_soft_delete_on_destroy = false
    }
  }
  subscription_id = var.subscription_id
  # Providers were registered manually; don't try to register them again.
  resource_provider_registrations = "none"
}
