terraform {
  required_version = ">= 1.10"

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 5.8"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.9"
    }
  }

  # Settings come from -backend-config (scripts/terraform.sh). Every plan and apply takes the
  # blob lease; nothing here or in the workflows skips it.
  backend "azurerm" {
    use_azuread_auth = true
  }
}

# Subscription and tenant come from ARM_SUBSCRIPTION_ID and ARM_TENANT_ID; in the pipeline the
# identity is the run's OIDC token. Providers are registered by the bootstrap, not here.
provider "azurerm" {
  storage_use_azuread             = true
  resource_provider_registrations = "none"

  # No Application Insights: Azure links its generated alert rule to a subscription-wide
  # action group outside the window group, and nothing here reads its telemetry.
  features {
    # A purge acts at subscription scope, where the window identities have no rights; Azure
    # purges a deleted AI account itself after 48 hours.
    cognitive_account {
      purge_soft_delete_on_destroy = false
    }
  }
}
