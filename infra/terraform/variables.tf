variable "subscription_id" {
  description = "Azure subscription ID."
  type        = string
}

variable "resource_group_name" {
  description = "Existing resource group to deploy into."
  type        = string
  default     = "rg-inventarmind"
}

variable "name_prefix" {
  description = "Short lowercase alphanumeric prefix used to name resources (max 14 characters)."
  type        = string
  default     = "inventarmind"

  validation {
    condition     = can(regex("^[a-z][a-z0-9]{2,13}$", var.name_prefix))
    error_message = "name_prefix must be 3-14 lowercase letters/digits and start with a letter."
  }
}

variable "postgres_admin_username" {
  description = "Administrator username for PostgreSQL."
  type        = string
}

variable "postgres_admin_password" {
  description = "Administrator password for PostgreSQL. Supply via TF_VAR_postgres_admin_password."
  type        = string
  sensitive   = true
}

variable "postgres_location" {
  description = "Region for PostgreSQL. Burstable SKUs are not available to this subscription in swedencentral, so the database lives in northeurope."
  type        = string
  default     = "northeurope"
}

variable "postgres_sku_name" {
  description = "PostgreSQL Flexible Server SKU."
  type        = string
  default     = "B_Standard_B1ms"
}

variable "postgres_zone" {
  description = "Availability zone for PostgreSQL (1, 2 or 3). Empty lets Azure choose."
  type        = string
  default     = ""
}

variable "openai_api_key" {
  description = "Optional OpenAI API key. Leave empty to run the agents in deterministic fallback mode. Supply via TF_VAR_openai_api_key."
  type        = string
  default     = ""
  sensitive   = true
}

variable "auth_enabled" {
  description = "Require Microsoft Entra ID sign-in on the API. Keep true for any internet-facing deployment."
  type        = bool
  default     = true
}

variable "entra_tenant_id" {
  description = "Entra tenant that issues the API access tokens."
  type        = string
  default     = ""
}

variable "entra_api_client_id" {
  description = "Client ID of the Entra app registration that represents the API (token audience)."
  type        = string
  default     = ""
}

variable "sandbox_proposals_enabled" {
  description = "Enable creation of sandbox-only proposals; this does not enable Business Central dispatch."
  type        = bool
  default     = false
}

variable "bc_purchasing_secret_name" {
  description = "Optional name of an existing Key Vault secret containing the Business Central purchasing client secret."
  type        = string
  default     = null

  validation {
    condition     = var.bc_purchasing_secret_name == null ? true : can(regex("^[a-zA-Z0-9-]{1,127}$", var.bc_purchasing_secret_name))
    error_message = "The purchasing secret name must be a valid Key Vault secret name."
  }
}

variable "bc_sandbox_verifier" {
  description = "Optional sandbox target and separate verifier identity. The verifier secret must already exist in this deployment's Key Vault."
  type = object({
    tenant_id            = string
    environment          = string
    company_id           = string
    purchasing_client_id = string
    verifier_client_id   = string
    secret_name          = string
    local_currency       = string
  })
  default = null

  validation {
    condition = var.bc_sandbox_verifier == null ? true : (
      can(regex("^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$", var.bc_sandbox_verifier.tenant_id)) &&
      can(regex("^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$", var.bc_sandbox_verifier.company_id)) &&
      can(regex("^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$", var.bc_sandbox_verifier.purchasing_client_id)) &&
      can(regex("^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$", var.bc_sandbox_verifier.verifier_client_id)) &&
      lower(var.bc_sandbox_verifier.verifier_client_id) != lower(var.bc_sandbox_verifier.purchasing_client_id) &&
      can(regex("^[a-zA-Z0-9-]{1,127}$", var.bc_sandbox_verifier.secret_name)) &&
      can(regex("^[A-Za-z0-9_-]{1,40}$", var.bc_sandbox_verifier.environment)) &&
      can(regex("^[A-Z]{3}$", var.bc_sandbox_verifier.local_currency))
    )
    error_message = "Provide valid sandbox target IDs, a separate verifier client ID, a Key Vault secret name, environment and currency."
  }
}

variable "bc_reader" {
  description = "Optional read-only Business Central identity. Needs bc_sandbox_verifier; the secret must already exist in this deployment's Key Vault."
  type = object({
    client_id   = string
    secret_name = string
  })
  default = null

  validation {
    condition = var.bc_reader == null ? true : (
      can(regex("^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$", var.bc_reader.client_id)) &&
      can(regex("^[a-zA-Z0-9-]{1,127}$", var.bc_reader.secret_name))
    )
    error_message = "Provide the reader's client ID and the Key Vault secret name."
  }
}

variable "replenishment_schedule_enabled" {
  description = "Sync Business Central and propose orders on a schedule. Proposals still need approval."
  type        = bool
  default     = false
}

variable "sandbox_replenishment_dispatch_enabled" {
  description = "Allow approved replenishment proposals to be sent to the pinned sandbox as Draft purchase orders."
  type        = bool
  default     = false
}

variable "bc_webhook_client_state_secret_name" {
  description = "Set to enable Business Central change notifications: the name of an existing Key Vault secret holding a long random string."
  type        = string
  default     = null

  validation {
    condition     = var.bc_webhook_client_state_secret_name == null ? true : can(regex("^[a-zA-Z0-9-]{1,127}$", var.bc_webhook_client_state_secret_name))
    error_message = "The secret name must be a valid Key Vault secret name."
  }
}

variable "dhl_api_key_secret_name" {
  description = "Set to track DHL shipments from manifests: the name of an existing Key Vault secret holding a DHL Shipment Tracking - Unified API key."
  type        = string
  default     = null

  validation {
    condition     = var.dhl_api_key_secret_name == null ? true : can(regex("^[a-zA-Z0-9-]{1,127}$", var.dhl_api_key_secret_name))
    error_message = "The secret name must be a valid Key Vault secret name."
  }
}

variable "negotiation_mail" {
  description = "Set to analyse supplier replies in a purchasing mailbox: its address, and an app registration with Mail.Read and Mail.Send limited to that mailbox, whose secret is in Key Vault. Supplier emails are sent to the model service."
  type = object({
    mailbox     = string
    tenant_id   = string
    client_id   = string
    secret_name = string
  })
  default = null

  validation {
    condition     = var.negotiation_mail == null ? true : can(regex("^[a-zA-Z0-9-]{1,127}$", var.negotiation_mail.secret_name))
    error_message = "The secret name must be a valid Key Vault secret name."
  }
}

variable "negotiation_send_enabled" {
  description = "Let an approver's click send the counter-offer. Changing the draft also needs sandbox_replenishment_dispatch_enabled."
  type        = bool
  default     = false
}

variable "azure_openai_enabled" {
  description = "Create a Microsoft Foundry resource and project with a gpt-6-luna deployment (EU data zone) and use it instead of OpenAI."
  type        = bool
  default     = false
}

variable "vendor_confirmation_enabled" {
  description = "Allow approvers to check a pasted supplier confirmation against the draft order. The pasted text is sent to the model service."
  type        = bool
  default     = false
}

variable "exception_strategy_enabled" {
  description = "Rank mitigation options for delay, supplier confirmation and demand spike exceptions. Stock, order and vendor figures are sent to the model service."
  type        = bool
  default     = false
}

variable "policy_memory_enabled" {
  description = "Learn lessons from rejected proposals and from drafts edited in Business Central. Order figures and rejection notes are sent to the model service."
  type        = bool
  default     = false
}

variable "demand_triage_enabled" {
  description = "Flag duplicate and unusually large sales orders before proposing replenishment. Customer numbers and order figures are sent to the model service when one is set."
  type        = bool
  default     = false
}

variable "order_priority_enabled" {
  description = "Mark which sales orders to protect when a delay leaves stock short. Order details and comments are sent to the model service."
  type        = bool
  default     = false
}

variable "stockout_brief_enabled" {
  description = "Add a short explanation to delay cards and proposals. Order, shipment and vendor references and quantities are sent to the model service when one is set."
  type        = bool
  default     = false
}

variable "demand_forecast_enabled" {
  description = "Forecast demand from posted sales and project stock day by day. Items without a planned weekly demand are then ordered on the forecast."
  type        = bool
  default     = false
}

variable "demand_scenarios_enabled" {
  description = "Let the model propose evidence-backed forecast increases for a person to include. Evidence and item figures are sent to the model service."
  type        = bool
  default     = false
}

variable "supplier_risk_enabled" {
  description = "The model reads approved, vendor-tagged reports and adds delivery risk buffers. Report quotes are sent to the model service."
  type        = bool
  default     = true
}

variable "supply_advice_enabled" {
  description = "The model recommends between costed supply choices. Order numbers, quantities and values are sent to the model service."
  type        = bool
  default     = true
}

variable "supervisor_questions_enabled" {
  description = "Answer supply risk questions in the Supervisor box. The question and the facts found are sent to the model service."
  type        = bool
  default     = true
}

variable "external_context_llm_enabled" {
  description = "Accept approved, sanitized reports and summarize them with the model service."
  type        = bool
  default     = true
}

variable "hygiene_enabled" {
  description = "Check daily for stale draft orders, failed manifest lines and stuck operations. Findings are sent to the model service when one is set."
  type        = bool
  default     = false
}

variable "packing_list_extraction_enabled" {
  description = "Allow approvers to draft manifest rows from a supplier's packing list. The document text is sent to the model service."
  type        = bool
  default     = false
}

variable "location_planning_enabled" {
  description = "Read stock by location for transfer advice. Needs version 1.1 of the AL extension published."
  type        = bool
  default     = false
}

variable "carrier_eta_enabled" {
  description = "Write carrier dates to the AL extension's own table (version 1.2) with the purchasing identity. Purchase orders are not changed."
  type        = bool
  default     = false
}

variable "api_image" {
  description = "Initial API image. CI/CD replaces it after the first deployment."
  type        = string
  default     = "mcr.microsoft.com/k8se/quickstart:latest"
}

variable "web_image" {
  description = "Initial frontend image. CI/CD replaces it after the first deployment."
  type        = string
  default     = "mcr.microsoft.com/k8se/quickstart:latest"
}

variable "web_custom_domain" {
  description = "Custom hostname for the frontend (DNS CNAME and asuid TXT records must exist). Empty = none."
  type        = string
  default     = ""
}

variable "tags" {
  type    = map(string)
  default = { application = "inventarmind" }
}
