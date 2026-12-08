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

  features {
    # Otherwise Application Insights adds its own alert rule and action group to the window
    # group, outside state: the window's inventory would never match what is live.
    application_insights {
      disable_generated_rule = true
    }
  }
}
