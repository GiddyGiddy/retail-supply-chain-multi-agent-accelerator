# InventarMind

InventarMind is a multi-agent supply chain assistant for retailers. It reads stock, sales and purchase orders from Dynamics 365 Business Central, spots shortages and shipment delays, compares vendors and transfer options, and prepares draft purchase orders. Built with FastAPI, React, PostgreSQL and a Business Central AL extension, and deployed to Azure Container Apps with Terraform and GitHub Actions.

## Current cloud deployment

InventarMind is deployed to Azure (resource group `rg-inventarmind`, Sweden Central) and managed with Terraform.

| Item | Value |
| --- | --- |
| Web app | https://inventarmind.giddyitsolutions.com (CNAME at name.com, managed certificate) |
| API | `inventarmind-api` Container App, `/health` reports healthy |
| Auth | Microsoft Entra ID (API app + SPA app registration, scope `access_as_user`) |
| Database | Azure Database for PostgreSQL Flexible Server (B1ms, North Europe) |
| Events | Event Hubs Kafka endpoint, Entra-only (SASL OAUTHBEARER via managed identity) |
| Secrets | Key Vault (`database-url`, `openai-api-key`), read by managed identity |
| CI/CD | GitHub Actions with OIDC builds images, pushes to ACR, updates the Container Apps |
| ERP | Business Central sandbox: live reads, replenishment after changes and every 6 hours, approved draft POs; standard dispatch disabled |

## Solution Architecture

![InventarMind solution architecture using Azure icons](./docs/solution-architecture.svg)

### Azure resources

- Container Apps environment `inventarmind-env` with `inventarmind-api` (port 8000) and `inventarmind-web` (port 80)
- Container Registry, Key Vault (RBAC), Log Analytics `inventarmind-logs`
- Event Hubs namespace with `inventory-events` and `approval-decisions` (local auth disabled)
- PostgreSQL Flexible Server, database `supply_chain`
- Azure OpenAI with a `gpt-6-luna` deployment (EU data zone, Entra-only)
- User-assigned managed identities for the API, web app and GitHub deploy

### Agents

The system has seven agents, each a node in one LangGraph graph
([`agents/graph/workflow.py`](agents/graph/workflow.py)). Every trigger (API
request or background loop) enters that graph and the Supervisor routes it: a
replenishment plan passes through Demand & Inventory, Allocation & Sourcing and
Procurement & Vendor, and any other job goes to the node of the agent that owns it.
Each agent has the same folder name in two places: `agents/<agent>/` holds its
graph node and model code, `backend/src/<agent>/` the parts that need the database.
What every agent shares (app, models, netting, planning parameters, integrations)
is at the top of `backend/src/`. Exception trade-offs and supplier negotiation run
as their own graphs inside their agent's node. The dashboard's **Agent
operations** panel shows whether each job uses the model, runs on code alone or is
off.

The diagram is generated from the graph. After changing the graph or the agent
catalog, run `python -m docs.agent_diagram` and paste its output here; a test
fails while they differ.

```mermaid
flowchart TD
    BC["Business Central"]
    IN["Manifests and outside sources"]
    TRIG["API requests and background loops"]
    BC --> TRIG
    IN --> TRIG
    TRIG --> orchestrator
    orchestrator["Supervisor / Orchestrator"]
    demand_inventory["Demand & Inventory"]
    allocation_sourcing["Allocation & Sourcing"]
    procurement_vendor["Procurement & Vendor"]
    external_context["External Context & Risk"]
    data_quality["Data Quality"]
    policy_memory["Policy Memory"]
    human_approval_hold{"You approve"}
    orchestrator <-->|"plan step 1"| demand_inventory
    orchestrator <-->|"plan step 2"| allocation_sourcing
    orchestrator <-->|"plan step 3"| procurement_vendor
    orchestrator <--> external_context
    orchestrator <--> data_quality
    orchestrator <--> policy_memory
    orchestrator -->|"when review is needed"| human_approval_hold
    procurement_vendor --> human_approval_hold
    human_approval_hold -->|"draft orders"| BC
    human_approval_hold --> policy_memory
    policy_memory -. "lessons" .-> orchestrator
    policy_memory -. "lessons" .-> allocation_sourcing
```

| Agent | Jobs | What the model (`gpt-6-luna`) does |
| --- | --- | --- |
| Supervisor / Orchestrator | Plans and routes the replenishment graph in a fixed order, retries twice then escalates to a person; [exception strategist](docs/BC_Integrations.md#exception--trade-off-strategist); [decision cards](docs/BC_Integrations.md#decision-cards); [supply risk questions](docs/BC_Integrations.md#ask-the-supervisor) | Ranks exception options; answers supply risk questions from recorded facts; writes the plan on the demo run only |
| Demand & Inventory | [Demand order check](docs/BC_Integrations.md#demand-order-check); [sales forecast and stock projection](docs/BC_Integrations.md#sales-forecast-and-stock-projection); [forecast increases from evidence](docs/BC_Integrations.md#forecast-increases-from-evidence); deficit = max(0, reorder point - (on hand + incoming due within lead time)), where the reorder point is the larger of the item's own, or safety stock + max(forecast lead-time demand, open orders); [delay impact](docs/BC_Integrations.md#shipment-delay-impact); demand spike detection; [order priority](docs/BC_Integrations.md#order-priority); [stockout brief](docs/BC_Integrations.md#stockout-brief) | Classifies unusual sales orders, proposes forecast increases from quoted evidence, marks which orders to protect and rewords the brief |
| Allocation & Sourcing | Transfer and vendor ranking by needed date, cost, lead time and reliability; [transfer advice](docs/BC_Integrations.md#transfer-advice-between-locations); split orders | Rates supplier risk, adds quoted delivery risk and recommends between costed choices |
| Procurement & Vendor | Draft order and unsent vendor email; [vendor confirmation check](docs/BC_Integrations.md#vendor-confirmation-check); [supplier negotiation](docs/BC_Integrations.md#supplier-negotiation) | Reads replies and recommends a counter-offer; maps the order on the demo run only, checked by code |
| External Context & Risk | [Weather, trends and shipment tracking](#external-context-advisory); report summaries. Advisory, except for forecast increases a person includes | Summarizes approved reports |
| Data Quality | Packing list reading and [manifest verification](docs/BC_Integrations.md#shipment-manifests-allocation-claims); [data hygiene watchdog](docs/BC_Integrations.md#data-hygiene-watchdog) | Reads packing lists; picks among hygiene fixes |
| Policy Memory | [Lessons from rejections and edits](docs/BC_Integrations.md#root-cause-and-policy-memory) | Suggests root causes and lessons from rejection notes |

Proposals wait in the approval queue; nothing is written to the ERP without human approval.

A run with no deficit creates no approval. Only one proposal per SKU and warehouse
can be open: pending, approved and still within its expected arrival date, or with
an uncertain dispatch outcome. Replenishment replaces a pending proposal that has
become too small; rejecting one instead pauses replenishment for that SKU. Failed runs
held for review do not block new proposals. The **Run supervisor workflow** button
still uses demo inputs; live data goes through
[replenishment from Business Central](docs/BC_Integrations.md#replenishment-from-business-central).

### Known gaps

- Approving a vendor proposal records a held PO handoff; automatic dispatch is not enabled.
- Live model calls have been tested with made-up documents only, not real supplier paperwork.
- Nothing emails suppliers or reads their replies unless [supplier negotiation](docs/BC_Integrations.md#supplier-negotiation) is set up;
  the first purchase order request is still sent by a person.
- `infra/k8s` is an unused alternative to Container Apps.
## Run locally

Requirements: Docker Desktop with Compose.

```powershell
Copy-Item .env.example .env
docker compose up --build
```

Open [http://localhost:5173](http://localhost:5173). The local profile leaves API authentication disabled so the app works without cloud credentials. To use Entra ID locally, set `AUTH_ENABLED=true` and configure the frontend and API values in `.env`; register a single-page application and expose the API scope `access_as_user`.

The API is available at [http://localhost:8000](http://localhost:8000), with OpenAPI docs at `/docs`. The consumer logs inventory and approval events from Kafka. Enter a high-level objective in the dashboard and run the supervisor workflow, then review the resulting proposal in the approval queue. The starter currently runs against demo inventory inputs.

The agents call a model when one is configured (see [Models](#models)); the supervisor uses `ORCHESTRATOR_MODEL` (`gpt-6-luna`) with `ORCHESTRATOR_REASONING_EFFORT=medium`. Without one, it uses a deterministic plan and records that choice. It never logs or returns hidden chain-of-thought; only a short plan summary is recorded. Failed agent nodes are retried up to two times before being routed to human review.

## Models

With `AZURE_OPENAI_ENDPOINT` set, every model call goes to Azure OpenAI, signed
in with Microsoft Entra ID (no API key). Otherwise `OPENAI_API_KEY` is used
with OpenAI directly. All calls default to `gpt-6-luna`; on Azure the model
settings name deployments. In Azure, `azure_openai_enabled` creates the resource
with a `gpt-6-luna` deployment that is processed within the EU data zone. The
calls are written for reasoning models (no `temperature`), so an override such as
`VENDOR_CONFIRMATION_MODEL` must also name one. To use Azure from your own machine,
run the API outside Docker (the container has no `az login`), set the endpoint,
and hold the `Cognitive Services OpenAI User` or `Foundry User` role on the
resource.

## External context (advisory)

The API can run a local, read-only MCP server over stdio for OpenWeatherMap,
the Apify Google Trends actor and one **shipment tracking provider per
shipment**: Terminal49, AfterShip or DHL. The application
calls fixed tools; the LLM cannot choose tools, adjust quantities or authorize
ERP writes. External data changes a forecast only through
[forecast increases from evidence](docs/BC_Integrations.md#forecast-increases-from-evidence), which a
person has to include. Results and provider failures appear on
the dashboard and are included in workflow state. Missing sources and expired
observations are flagged. The workflow still uses demo inventory and is not
suitable for operational ordering.

Collection is off by default. To enable it, set `EXTERNAL_CONTEXT_ENABLED=true`
and provide `EXTERNAL_CONTEXT_SCOPE` as a JSON object in the API environment.
For example, replace **all** placeholders with approved mappings before
enabling; the trends entry starts a paid actor run:

```json
{
  "weather": [{"latitude": 52.52, "longitude": 13.405, "location_id": "REPLACE-LOCATION"}],
  "trends": {
    "geography": "DE",
    "mappings": [{"keyword": "REPLACE-KEYWORD", "sku": "REPLACE-SKU", "location_id": "REPLACE-LOCATION"}]
  },
  "shipments": [
    {"provider": "terminal49", "reference": "REPLACE-TERMINAL49-SHIPMENT-UUID"},
    {"provider": "aftership", "reference": "REPLACE-AFTERSHIP-TRACKING-ID"},
    {"provider": "dhl", "reference": "REPLACE-DHL-TRACKING-NUMBER"}
  ]
}
```

Omit any unconfigured section; it will be reported as unavailable. Provide
`OPENWEATHER_API_KEY`, `APIFY_API_TOKEN`, `TERMINAL49_API_KEY`,
`AFTERSHIP_API_KEY` and `DHL_API_KEY` only for the providers you enable,
using Key Vault or another secret store. Shipment adapters are read-only and
use fixed provider endpoints. A `reference` is the provider's own stable
identifier, never a free-form number that could match another shipment:

| Provider | Reference | Read |
|---|---|---|
| `terminal49` | Terminal49 shipment ID (UUID) | `GET /v2/shipments/{id}`; requires a paid plan for read access |
| `aftership` | AfterShip tracking ID (32 hex) | `GET /tracking/2026-07/trackings/{id}` |
| `dhl` | DHL tracking number | `GET /track/shipments?trackingNumber=`; accepted only if exactly one shipment is returned and its ID equals the number (DHL can also match piece IDs and references) |

Each response must identify the shipment that was requested, or the source is
reported as unavailable. Timestamps without a UTC offset (for example a
date-only AfterShip estimate) are not guessed: the estimate is omitted and no
delay is derived. DHL is the exception: it omits the offset for times local to
the event, and delay alerts use only their calendar date. A `delivered` DHL
shipment counts as arrived. Terminal49 or AfterShip trackings must already exist; this
integration does not create or modify them. Provider calls verify TLS
certificates and never disable verification. If a trusted proxy or security
product re-signs HTTPS traffic (symptom: `CERTIFICATE_VERIFY_FAILED ... unable
to get local issuer certificate`), set `EXTERNAL_CONTEXT_SYSTEM_CA_STORE=true`
to use the operating system's certificate store (requires the `truststore`
package), or point `SSL_CERT_FILE` at a CA bundle. `HTTPS_PROXY` is also passed
to the MCP server. Adding a provider means adding
one adapter in `agents/external_context/adapters.py` and a provider entry in
`shipment_providers.py`. The Terminal49 and AfterShip shapes follow their
documentation and are **unverified**. DHL was checked against one delivered
German parcel; its in-transit delivery estimate is still unverified. Check a
provider with `live_check` before relying on it. The API database identity must be able to create
the external context tables.

Collection runs on two schedules, each reserved in a shared database before
providers are called:

- **Weather and shipment tracking** every 3 hours (set
  `EXTERNAL_CONTEXT_LIVE_INTERVAL_HOURS`, 1–24, default 3), because their
  observations expire after 6 hours. With the default and the maximum of 20
  locations and 20 shipments, that is up to 160 weather calls and 160 calls per
  shipment provider per day; check these against your plan limits.
- **Google Trends** once per UTC day, including one Apify actor run capped at
  **USD 2 per run**. This is not a monthly budget; a daily run could cost up
  to USD 62 in a 31-day month.

An interrupted or failed attempt is not automatically retried within its slot
or day, and the dashboard reports that collection as unavailable. The latest
completed run of each schedule is merged on the dashboard. Resolved shipments
from current manifests are tracked automatically, after any configured
`shipments` and within the same limit of 20; rows whose PO line is received are
dropped, and a newly resolved shipment is picked up at the next weather and
shipment slot. `EXTERNAL_CONTEXT_SCOPE` may be empty when manifests are the only
source. An invalid scope disables collection. Provider credentials
must be configured before enabling; no actor runs are started by default.
Google Trends values are relative search interest, not units of demand.
The actor's sampling, rescaling, truncation and availability must be evaluated
before operational use.

Collected shipment events remain unmatched on their own, and no provider claim
about an affected PO is trusted. A Business Central PO record alone does not
establish which shipment contains its lines; only a verified manifest line does,
and that is what the [delay impact](docs/BC_Integrations.md#shipment-delay-impact) check uses.

The shipment mapping foundation defines an **unverified allocation candidate**
with BC tenant, environment, company, PO and line identifiers; shipment and
optional container identifiers; item, quantity and unit; and time-bounded
evidence. The contract does not verify evidence or connect an allocation source.
The database has a candidate table and an internal staging helper, but no
ingestion endpoint or source adapter. Candidates are constrained to
`unverified`, are not deduplicated or reconciled, and cannot establish PO
impact. Quantity storage accepts at most 38 digits and 12 decimal places.
The MCP
client and snapshot reader remove any provider-supplied PO-impact claims and
keep shipment events unmatched. Invalid shipment observations are unavailable,
not inferred matches. A future source integration must establish allocation
authority, freshness, quantity and unit compatibility before changing this.

## Business Central integration and features

The [BC Integrations](docs/BC_Integrations.md) guide covers the connection to
Business Central: the AL extension, the data read and written, and sandbox
dispatch. It also describes the features built on that data, including
replenishment, shipment manifests and delay impact, Supervisor questions,
forecasting, vendor confirmation, negotiation and data hygiene.

## Authentication

The React dashboard signs users in with Microsoft Entra ID and requests an API
access token using the `access_as_user` scope. FastAPI validates the token's
signature, issuer, audience, and expiry. Authenticated users can read the
approval queue; approval, rejection, sandbox testing, dispatch, and recovery
require the `PurchaseOrder.Approver` application role. Users without that role
receive HTTP 403 for approver actions.

To configure an authenticated deployment:

1. Register an API application, expose the `access_as_user` scope, and define
   the `PurchaseOrder.Approver` app role. Assign the role to approvers in the
   API enterprise application; users may need to sign in again to get a new token.
2. Register a single-page application with the frontend origin as a redirect
   URI and grant it access to the API scope.
3. Configure the API with `AUTH_ENABLED=true`, `ENTRA_TENANT_ID`, and
   `ENTRA_API_CLIENT_ID`. Configure the frontend with `VITE_AUTH_ENABLED=true`,
   `VITE_ENTRA_TENANT_ID`, `VITE_ENTRA_CLIENT_ID`, and `VITE_ENTRA_API_SCOPE`.

The local development profile disables authentication and does not enforce the
approver role; never expose that profile publicly. Business Central uses
separate service-to-service identities and Key Vault secrets, described in
[Business Central (ERP)](docs/BC_Integrations.md#business-central-erp).

## Repository map

```text
frontend/                 React HITL dashboard and approval queue
backend/src/              FastAPI app and database; backend/src/<agent>/ holds each agent's data side
agents/graph/             The one LangGraph graph, its state and the agent catalog
agents/<agent>/           One folder per agent (orchestrator, demand_inventory, ...)
agents/guardrails/, tools/  Shared rules and ERP adapters
infra/terraform/          Azure infrastructure (Container Apps, PostgreSQL, Event Hubs, Key Vault)
infra/k8s/                 Kubernetes manifests
.github/workflows/         Image build and Container Apps deploy (OIDC)
docs/                      BC integrations guide, solution architecture diagram (SVG) and agent diagram script
```

## Azure deployment

1. **Terraform** (from `infra/terraform`; copy `terraform.tfvars.example` to `terraform.tfvars`). State is kept in Azure Storage, which locks it during changes. For a new deployment, first create a storage account and a `tfstate` container, give yourself `Storage Blob Data Contributor` on the account, and put your own values in `backend.hcl`. Keep blob versioning on and public and shared-key access off: the state contains the database password and OpenAI key.

   Supply secrets through the environment, never files:

   ```powershell
   $env:TF_VAR_postgres_admin_password = Read-Host -MaskInput "Postgres password"
   $env:TF_VAR_openai_api_key = Read-Host -MaskInput "OpenAI API key"
   terraform init '-backend-config=backend.hcl'; terraform plan; terraform apply
   ```

   Keep the quotes: PowerShell otherwise splits the argument at the dot. Set both
   variables on every run; an empty OpenAI key makes Terraform remove that secret.
   For an existing deployment both are in Key Vault (`openai-api-key`, and the
   password inside `database-url`). With `azure_openai_enabled = true` the app
   no longer uses the OpenAI key; keeping it lets you switch back by turning the
   setting off.

   Terraform refuses to destroy the Key Vault (`prevent_destroy`), so a full
   `terraform destroy` stops with an error. Before removing that guard, check the
   vault for secrets this configuration does not manage.

   For live Business Central, store the purchasing, reader and verifier client
   secrets in Key Vault, then set `bc_sandbox_verifier`, `bc_reader`,
   `replenishment_schedule_enabled` and
   `sandbox_replenishment_dispatch_enabled`. To track DHL shipments named in
   manifests, store the API key in Key Vault and set `dhl_api_key_secret_name`.
   Terraform does not configure the other carriers, weather or trends.
2. **GitHub Actions**: the deploy identity uses OIDC federation. Set the secrets `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID` and the variables listed in `.github/workflows/deploy.yml`. Pushes to `main` build and roll out new images only; Terraform changes are applied manually.
3. **Custom domain** (frontend only): at the DNS host add `CNAME inventarmind` -> the web Container App FQDN and `TXT asuid.inventarmind` -> the environment verification ID, then run `az containerapp hostname add` and `az containerapp hostname bind` for a managed certificate. Add the new origin to `CORS_ORIGINS` and the SPA redirect URIs in Entra.
## Development checks

```powershell
python -m pytest backend/tests
npm --prefix frontend install
npm --prefix frontend run build
```

See `.env.example` for local settings. Never commit `.env` or production credentials.