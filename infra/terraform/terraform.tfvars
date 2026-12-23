subscription_id         = "68e4a31c-83b0-4db6-afd3-c0e780b8ac25"
resource_group_name     = "rg-inventarmind"
name_prefix             = "inventarmind"
postgres_admin_username = "supplyadmin"

# Secrets are never stored here. Set them in your shell instead:
#   $env:TF_VAR_postgres_admin_password = "<strong password>"
#   $env:TF_VAR_openai_api_key          = "<optional>"

# Filled in after the Entra app registrations exist (step 5):
# entra_tenant_id     = "fd58bbca-b54d-436b-a7bc-3cb0e2c1181a"
# entra_api_client_id = "<api app client id>"

entra_tenant_id     = "fd58bbca-b54d-436b-a7bc-3cb0e2c1181a"
entra_api_client_id = "4ea32a70-966a-48bb-bc85-35b908e18a24"

web_custom_domain = "inventarmind.giddyitsolutions.com"

sandbox_proposals_enabled = false
bc_purchasing_secret_name = "bc-purchasing-client-secret"
bc_sandbox_verifier = {
  tenant_id            = "a06a9946-783a-4818-b772-9d85ac1827a9"
  environment          = "InventarMind_BC"
  company_id           = "72839efa-33d7-f111-9260-e4fade46006f"
  purchasing_client_id = "2baca173-a519-43f7-b902-313d3568cf51"
  verifier_client_id   = "0810c38e-0bbb-4e83-bc2c-ed98acda3370"
  secret_name          = "bc-sandbox-verifier-client-secret"
  local_currency       = "EUR"
}
bc_reader = {
  client_id   = "38e65f65-7a98-49a9-b807-0860ad5974ba"
  secret_name = "BC-READ-CLIENT-SECRET"
}
replenishment_schedule_enabled         = true
sandbox_replenishment_dispatch_enabled = true
bc_webhook_client_state_secret_name    = "bc-webhook-client-state"
dhl_api_key_secret_name                = "dhl-api-key"
vendor_confirmation_enabled            = true
packing_list_extraction_enabled        = true
location_planning_enabled              = true
carrier_eta_enabled                    = true
azure_openai_enabled                   = true
