# InventarMind

Human-supervised multi-agent supply-chain replenishment: a React dashboard, a FastAPI API, a LangGraph agent workflow, PostgreSQL, Kafka events, and Azure deployment via Terraform and GitHub Actions.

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
catalog, run `python -m agents.graph.diagram` and paste its output here; a test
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
| Supervisor / Orchestrator | Plans and routes the replenishment graph in a fixed order, retries twice then escalates to a person; [exception strategist](#exception--trade-off-strategist); [decision cards](#decision-cards) | Ranks exception options; writes the plan on the demo run only |
| Demand & Inventory | [Demand order check](#demand-order-check); [sales forecast and stock projection](#sales-forecast-and-stock-projection); [forecast increases from evidence](#forecast-increases-from-evidence); deficit = max(0, reorder point - (on hand + incoming due within lead time)), where the reorder point is the larger of the item's own, or safety stock + max(forecast lead-time demand, open orders); [delay impact](#shipment-delay-impact); demand spike detection; [order priority](#order-priority); [stockout brief](#stockout-brief) | Classifies unusual sales orders, proposes forecast increases from quoted evidence, marks which orders to protect and rewords the brief |
| Allocation & Sourcing | Transfer and vendor ranking by needed date, cost, lead time and reliability; [transfer advice](#transfer-advice-between-locations); split orders | Rates supplier risk, adds quoted delivery risk and recommends between costed choices |
| Procurement & Vendor | Draft order and unsent vendor email; [vendor confirmation check](#vendor-confirmation-check); [supplier negotiation](#supplier-negotiation) | Reads replies and recommends a counter-offer; maps the order on the demo run only, checked by code |
| External Context & Risk | [Weather, trends and shipment tracking](#external-context-advisory); report summaries. Advisory, except for forecast increases a person includes | Summarizes approved reports |
| Data Quality | Packing list reading and [manifest verification](#shipment-manifests-allocation-claims); [data hygiene watchdog](#data-hygiene-watchdog) | Reads packing lists; picks among hygiene fixes |
| Policy Memory | [Lessons from rejections and edits](#root-cause-and-policy-memory) | Suggests root causes and lessons from rejection notes |

Proposals wait in the approval queue; nothing is written to the ERP without human approval.

A run with no deficit creates no approval. Only one proposal per SKU and warehouse
can be open: pending, approved and still within its expected arrival date, or with
an uncertain dispatch outcome. Replenishment replaces a pending proposal that has
become too small; rejecting one instead pauses replenishment for that SKU. Failed runs
held for review do not block new proposals. The **Run supervisor workflow** button
still uses demo inputs; live data goes through
[replenishment from Business Central](#replenishment-from-business-central).

### Known gaps

- Approving a vendor proposal records a held PO handoff; automatic dispatch is not enabled.
- Live model calls have been tested with made-up documents only, not real supplier paperwork.
- Nothing emails suppliers or reads their replies unless [supplier negotiation](#supplier-negotiation) is set up;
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
[forecast increases from evidence](#forecast-increases-from-evidence), which a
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
and that is what the [delay impact](#shipment-delay-impact) check uses.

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

The `business-central-extension/` project is a **read-only AL extension design**
for BC 29 / AL runtime 18 (IDs 50000–50099). It defines the
`ASN Shipment Allocation` table and a read-only API page
(`inventarmind/logistics/v1.0`, entity set `shipmentAllocations`) that
exposes `ShipmentAllocationRecord`s as specified in
[allocation_contract.py](agents/external_context/allocation_contract.py).
Each record states the **shipped** quantity of one BC purchase line (joined by
PO number and line number, which equals the API line's `sequence`) on one
tracked shipment, identified by `shipmentProvider` (`TERMINAL49`, `AFTERSHIP`
or `DHL`) and the provider's own `shipmentReference`, with a source record ID, revision, status and
observation time. Reservation and outbound-demand fields (for example
`allocatedQuantity`) are rejected by the contract because reserved stock is not
the quantity aboard a shipment. The extension contains no insert path, HTTP
calls or ERP updates: **how the logistics source populates the table is not yet
defined**, and nothing is ingested by this application.

The extension also publishes a read-only item planning page
(`inventarmind/planning/v1.0`, entity set `itemPlanningParameters`, permission
set `IM Planning Read`) used by
[replenishment](#replenishment-from-business-central). Version 1.3 adds item
units of measure (entity set `itemUnitsOfMeasure`, same API and permission set)
for the [data hygiene watchdog](#data-hygiene-watchdog). Version 1.4 adds
customer priorities and sales order comments (`customerPriorities`,
`salesOrderComments`) for [order priority](#order-priority). Version 1.5 adds
posted sales by location (`itemSalesHistory`) for the
[sales forecast](#sales-forecast-and-stock-projection). Version 1.6 adds the
item vendor catalog and purchase prices (`itemVendors`, `purchasePrices`) for
[alternative vendors](#replenishment-from-business-central).

The AL compiles against the BC 29.0 symbols with `CodeCop` and
`PerTenantExtensionCop`, and has been published to the project sandbox, where the
planning page was read successfully. The ASN allocation table and page are not
used yet. The app ID is part of the extension's identity; do not change it after
deployment without planning a data migration. Open `business-central-extension/`
as its own VS Code folder to publish it.

### Shipment manifests (allocation claims)

Suppliers, forwarders or 3PLs describe which PO lines and quantities are in which
container or parcel. An approver submits these on the dashboard's **Manifests**
page (`/manifests`), or with `POST /api/shipment-manifests` (`GET` lists the
latest revision of each). The page also revises, cancels, resolves and validates
them and shows why a row is unverified. Two
formats are accepted: a nested JSON document (one shipment, many containers or
parcels) or flat CSV with the columns `allocation_id, po_number, po_line_no,
item_sku, gtin, allocated_qty, uom, transport_mode, carrier_scac,
master_bol_or_tracking, container_or_sscc, tracker_provider, etd_utc` (`gtin` and
`etd_utc` optional). Both become one row per allocation, so one PO line can be
split across several containers or parcels, and one shipment can carry several POs.

- Ocean rows need a master BOL and container number and are tracked with
  `terminal49`. Parcel rows need a carrier tracking number (and optional SSCC)
  and are tracked with `aftership` or `dhl`. A mismatch rejects the manifest.
- A submission is stored whole or not at all. Quantities must be positive
  decimals; control characters, duplicate allocation IDs, unknown columns and
  more than 5,000 rows are rejected.
- Each submission carries an explicit `revision`. A later revision **replaces
  the entire earlier manifest**; a row that disappears is never inferred to be
  cancelled. Re-sending identical content is accepted as a no-op, different
  content under an existing revision or an older revision is rejected (409), and
  `status: "cancelled"` is explicit and final.
- Manifests are scoped to the configured BC tenant, environment and company and
  record the source type, submitter and receipt time. The raw file is not kept,
  only a hash of its normalized content.

**Drafting from a packing list.** With `PACKING_LIST_EXTRACTION_ENABLED=true`
and a [model service](#models) (in Azure, `packing_list_extraction_enabled`), the
Manifests page also accepts a supplier's packing list or invoice as a PDF (text
only, at most 5 MB and 20 pages; scans are not read) or pasted text. A model
(`PACKING_LIST_MODEL`, default `gpt-6-luna`) extracts the rows, and the result
is placed in the form as CSV. **Nothing is stored until you check it and submit
it**, after which resolving and validation work as for any manifest.

The PO line number and unit come from the latest saved BC snapshot when one open
line matches the order and item; quantities come only from the document. Values
not found in the text are left empty and listed, container numbers are checked
against their check digit, and a stated total is compared with the rows. **Rows
can still be missed or a wrong number picked**, so compare every row with the
document. Items shown only under the supplier's own numbers are not matched. The
document, including any names and addresses in it, is sent to the model service.

Stored rows start as **unverified claims** from the submitter. Two further steps
act on them, both approver-only and both read-only toward providers and BC:
1. **Resolve** (`POST /api/shipment-manifests/{id}/resolve`) looks up each
   distinct shipment key once (at most 50 per manifest) and records the outcome
   per row; `GET /api/shipment-manifests/{id}/lines` shows it.
   - `terminal49`: the master BOL is looked up with the exact-match shipment
     number filter. Exactly one shipment must match the BOL **and** carrier
     SCAC, and each row's container must be one of its containers.
   - `aftership`: the tracking number is looked up and exactly one tracking
     with the mapped carrier slug must match. Carrier codes are never guessed:
     set `SHIPMENT_CARRIER_SLUGS` to an explicit JSON mapping such as
     `{"DHL": "dhl"}`; an unmapped code stays unresolved. This lookup follows
     AfterShip's documented list filters and is not yet verified on real data.
   - `dhl`: the tracking number is its own reference (the tracking adapter
     checks the response identity when data is read).
   - Outcomes are `resolved`, `unresolved` (`not_found`, `carrier_mismatch`,
     `carrier_unmapped`, `container_not_on_shipment`), `ambiguous`
     (`multiple_matches`) or `error` (credentials, provider or network
     failures). Only the latest active revision can be resolved. Registering
     shipments with a provider is not done here.
2. **Validate** (`POST /api/shipment-manifests/validate`) re-checks every row of
   every current manifest against the latest **saved** BC snapshot (no BC call
   is made; load one first). A row becomes `verified` only if all of these hold:
   - its shipment is resolved, and the resolution is fresh;
   - the BC snapshot is fresh;
   - the PO number and line number match exactly one snapshot line (the API
     line's `sequence`);
   - the item number matches and the unit matches. Units are compared as codes;
     use `ALLOCATION_UOM_ALIASES` (for example `{"PCS": "STK"}`) for explicit
     equivalences. No quantity is ever converted. Supplier GTINs are stored but
     not yet compared;
   - the sum of allocated quantities for that PO line across **all** current
     manifests does not exceed its ordered quantity, and the line is not
     already fully received.

   Freshness is `ALLOCATION_MAX_AGE_HOURS` (default 24, 1-168). Every other row
   stays `unverified` with reason codes such as `shipment_unresolved`,
   `po_line_not_found`, `item_mismatch`, `unit_mismatch`, `over_allocated`,
   `line_fully_received`, `resolution_stale`, `manifest_not_current` and
   `revalidation_required`. Submitting a newer revision or a cancellation
   demotes the older rows immediately, and re-resolving a manifest resets its
   rows until they are validated again.

"Verified" means the declaration is consistent with BC and matches exactly one
tracked shipment (a DHL number is accepted as its own reference without a lookup
until tracking reads it). It does **not** mean the goods were physically loaded,
and it is a snapshot in time. Every saved BC snapshot, including a scheduled one,
revalidates current manifests automatically.

While tracking collection is enabled (`EXTERNAL_CONTEXT_ENABLED=true`), a
successful lookup older than half of `ALLOCATION_MAX_AGE_HOURS` is repeated at
the start of the next weather and shipment slot, at most 50 per slot, and the
manifests are revalidated. Rows whose PO line is received or gone are left alone,
and rows that never resolved still need a manual resolve. This adds about two
lookup calls per shipment per day with the defaults. A failed call (credentials,
provider or network) keeps the earlier result, which still expires on its
original time; a definite answer such as `not_found` replaces it. Without
collection, or with an interval close to the maximum age, resolve again yourself.
Verified rows feed the delay impact check below, and the earlier
`shipment_allocation_candidates` table is not populated by this flow.

### Shipment delay impact

The dashboard's **Check delay impact** button calls `GET /api/delay-impacts`
(approver only). It reads saved data and makes no provider or ERP call. To get a
result:

1. **Load open PO lines**, which also saves company-wide item stock and unshipped
   sales lines.
2. On the **Manifests** page, submit a shipment manifest and choose **Resolve and
   validate**. Later snapshots revalidate it automatically, and tracking
   collection repeats the lookup before it expires.
3. Wait for a tracking collection that covers the resolved shipments.

For each verified line, the latest current carrier date replaces BC's expected
receipt date when it is later. Terminal49 dates get `DELAY_INBOUND_BUFFER_DAYS`
added (default 3, 0-30). Stock, receipts and sales are replayed in date order
with and without the delay, and only the extra shortfall is reported. Lines
that cannot be assessed are listed with a reason, so an empty result does not
mean there is no risk.

Limits: the affected sales orders are worked out from company-wide stock; open
sales orders are the only demand (no forecast, safety stock, reservations or
production); only released purchase orders are counted as supply; and items
whose purchase or sales lines use a unit other than the base unit are not
assessed. Nothing is written to Business Central and no proposal is created.

#### Transfer advice between locations

With `BC_LOCATION_PLANNING_ENABLED=true` (in Azure, `location_planning_enabled`)
the check also looks at each location that a late purchase line was due at. If
the delay leaves that location short, even when company-wide stock is enough, it
names other locations with spare stock. **It only advises; no transfer order is
created.**

It needs version 1.1 of `business-central-extension/`, which adds read-only API
objects for stock by location, stockkeeping units, open transfer lines and
transfer route times. Reload the open PO lines after enabling it.

- A source location keeps what its own open sales, outgoing transfers and safety
  stock need: the stockkeeping unit's value, or the item card's if the location
  has none. Stock still on its way to it is not counted.
- Transit days come from the transfer route's shipping agent service, plus the
  warehouse handling times. Without them the suggestion says the time is unknown.
  Calendars and weekends are ignored.
- Reservations, bins and variants are not considered. Stock without a location
  is never suggested, because a transfer order needs a location at both ends;
  for the same reason, lines without a location are not checked this way.
- Overdue transfers that have not shipped are not counted as arriving.
- Short locations share one pool of spare stock, so the same units are never
  suggested twice. Stock that arrives in time is shared out first, to the location
  running short earliest.

#### Carrier dates in Business Central

With `BC_CARRIER_ETA_ENABLED=true` (in Azure, `carrier_eta_enabled`) purchase
order lines in Business Central show a **Carrier-Based Receipt Date** and the
**Carrier ETA** for verified manifest lines. The receipt date adds the inbound
days for ocean shipments and is never in the past.

- Every 10 minutes the app makes the extension's `IM Carrier ETA` table match
  current tracking, using the purchasing identity. **It writes nothing else.**
  It works only against the pinned sandbox.
- The order changes only when a planner chooses **Accept Carrier Date** on the
  line. Planning uses the new date at its next run.
- A date disappears when tracking no longer supports it, and expires with its
  tracking observation if the app stops updating.

It needs version 1.2 of `business-central-extension/`. Assign `IM Carrier ETA
Write` to the purchasing app, and `IM Carrier ETA Read` to planners who do not
have broad permissions; without it they see empty columns.

#### Decision cards

When a delay causes a shortage, the dashboard shows a card for the item
comparing four options. Approvers choose one; the choice and who made it are
kept.

| Option | Figures from | Choosing it |
|---|---|---|
| Wait | the delay check | records the choice |
| Transfer | [transfer advice](#transfer-advice-between-locations) | records the choice; create the transfer order yourself |
| Buy | item card or planning file: fastest vendor, minimum order quantity and multiple; the total includes the planning file's delivery cost, the order itself does not | creates a proposal in the approval queue |
| Expedite | you: Business Central holds no expedite cost or time | records your cost and new arrival date |

- A card is valid until its tracking data expires or the first short date
  passes. It is **withdrawn only when the data shows the shortage is gone**;
  missing or stale tracking lets it expire instead.
- A choice is refused if the figures changed after you loaded the card.
- After a choice, a new card appears only if the shortage grows or gets earlier.
- Buying does not cancel the late order, so the extra stock still arrives.
- Cards are refreshed every 10 minutes and when the dashboard loads them.
  Nothing is sent to a planner; no one is notified.

#### Live provider check

`python -m agents.external_context.live_check weather|trends ...` and
`live_check shipment --provider terminal49|aftership|dhl --reference <id>` run
one provider through the real stdio MCP client and prints only a sanitized
structure summary (counts, field types, timestamp ranges), never credentials
or raw payloads. It exits non-zero unless the source is `available`. Set the
provider credentials in the environment first. `trends` starts a paid Apify run
(capped at USD 2) and requires `--confirm-paid-run`. Only DHL has been checked
against a live response; use the summaries to confirm the other payloads match the
documented assumptions (for example the Terminal49 plan
that permits reads, and that OpenWeather's five-day forecast is sufficient without alerts).

### Exception & trade-off strategist

Set `EXCEPTION_STRATEGY_ENABLED=true` (in Azure, `exception_strategy_enabled`).
The `gpt-6-luna` supervisor then ranks mitigation options when live data hits one
of these exceptions:

| Trigger | Raised when | Needs |
| --- | --- | --- |
| Inbound delay | the [delay impact check](#shipment-delay-impact) finds a company-wide or location shortage before the carrier's new date. Checked every ten minutes and on each `GET /api/delay-impacts` | verified manifests and current tracking |
| Supplier confirmation | a [vendor confirmation check](#vendor-confirmation-check) finds less quantity, a higher price or a later date | `VENDOR_CONFIRMATION_ENABLED` |
| Demand spike | after a [Business Central change](#business-central-change-notifications), a planned item's open sales demand grew by at least `EXCEPTION_DEMAND_SPIKE_PERCENT` (default 50) of the larger of the previous demand, safety stock and two weeks of forecast, **and** there is a severe forecast or a search-interest spike | `BC_WEBHOOKS_ENABLED` and [external context](#external-context-advisory) |

A forecast is severe with a thunderstorm, snow, squall, tornado or ash, or a
temperature of at least 35 °C or at most -10 °C, at any configured location. A
search spike is a keyword mapped to the item whose latest value is 50% and 20
points above its earlier average.

Code calculates three options from the latest Business Central snapshot,
verified manifests, location stock and vendor tiers:

- **A, split expedited buy:** the missing quantity from the vendor tier that
  covers it best. After a price rise alone, a cheaper vendor that is no later.
- **B, rebalance and partly backorder:** spare stock from other locations, and
  which orders sales should be told about: the latest due, or those
  [order priority](#order-priority) says can wait. Moving stock cannot fix a
  company-wide shortage.
- **C, do nothing:** which orders slip and by how much. It counts as absorbable
  if nothing is short or the delay is within `EXCEPTION_ABSORB_DAYS` (default 3).

The model receives this as read-only data and has no tools. It ranks the three,
gives a rationale and risk for each, and may choose another costed vendor tier
for A. It cannot change figures or recommend an impossible option. Without a
model, or if its answer is unusable, fixed rules rank them and the card says so.
It uses `ORCHESTRATOR_MODEL` and `ORCHESTRATOR_REASONING_EFFORT`. Item numbers,
order numbers, quantities, vendor codes and costs are sent to the model service.

The dashboard shows the ranked matrix. Choosing is re-checked against current
data. **A** creates a pending purchase proposal; **B** and **C** only record the
choice, so create any transfer order in Business Central and tell sales
yourself. The app never changes existing purchase orders, creates transfer
orders or sends messages. Without [order priority](#order-priority), the
latest-due order waits first.

#### Order priority

Set `ORDER_PRIORITY_ENABLED=true` (in Azure, `order_priority_enabled`) with the
strategist. For a delay with two or more open sales orders, a model
(`ORDER_PRIORITY_MODEL`, default `gpt-6-luna`) marks each order **protect**,
**normal** or **can wait** and says why. Code then serves protected orders first
and those that can wait last, so options A to C show who is really affected. The
total shortage stays the same, and the model cannot change a quantity or date.
Spare stock at other locations also covers protected orders everywhere before
the rest.
The exception card lists the marked orders. Without a model, or if it fails, the
latest-due order waits.

The model reads the customer number, order dates, partial shipping preference and
external document number of each order. With extension 1.4 published and
`BC_PLANNING_API_ENABLED=true` it also reads the customer card's **Priority** (1
is taken as the highest) and the order's comments. No names or addresses are
read, but **comments are sent to the model service and kept in snapshots**, so
keep personal details out of them. Other exception types keep due-date order.

#### Stockout brief

Set `STOCKOUT_BRIEF_ENABLED=true` (in Azure, `stockout_brief_enabled`) to add a
two or three sentence **Why** to delay decision cards and to replenishment
proposals. Code states the facts; a model (`STOCKOUT_BRIEF_MODEL`, default
`gpt-6-luna`) only rewords them with placeholders that code fills in. A draft with
its own figures is rejected and the fixed wording is shown, as it is without a
model. Card briefs are reworded in the background within ten minutes. Item,
order, shipment and vendor references and quantities are sent to the model
service.

Several vendors per item come from Business Central's
[vendor catalog](#replenishment-from-business-central) or the planning file
(which can also list an air-freighted option with its own price and lead time).
Without location stock (`BC_LOCATION_PLANNING_ENABLED`), B offers only the
backorder.

### Replenishment from Business Central

The standard API does not expose safety stock, lead time or an item's vendor.
There are two sources, and they can be combined.

**Item cards (recommended).** Publish `business-central-extension/`, grant the
read app the `IM Planning Read` permission set and set
`BC_PLANNING_API_ENABLED=true`. An inventory item is planned when it has a
**Vendor No.** and a reorder point or safety stock. Lead time comes from the item
vendor, then the item, then the vendor card; minimum order quantity, order
multiple and last direct cost come from the item. A card is skipped, with a
reason, if it is not replenished by purchase, is blocked, has no lead time or
cost, or its vendor uses a foreign currency. Cards hold no demand forecast; see
the [sales forecast](#sales-forecast-and-stock-projection). Stockkeeping units
are ignored.

**Alternative vendors** (extension 1.6). A vendor is compared with the card's
vendor when it is in the item's **Vendor Catalog**, is not blocked, has a lead
time and has a current purchase price in the company currency and the item's base
unit. Purchase price lists are read, or the older purchase prices where the
company still uses those. The price for the smallest quantity counts, so
discounts for larger quantities are not applied, and its minimum quantity becomes
that vendor's minimum order. The card's vendor is priced the same way when it has
a current price, and otherwise at last direct cost. Alternatives change who an
order goes to, not how much is needed: the planning window stays the card
vendor's lead time. Business Central holds no freight or capacity.

**Planning file.** Copy
[planning.example.json](./planning.example.json) to `planning.json` (ignored by
git), replace the values and set `REPLENISHMENT_PLANNING_FILE` to its path. A
file entry replaces the whole item card for that SKU, including its catalog
vendors, and can add several vendors, a `weekly_demand` forecast or a
foreign-currency price. A vendor may also have `delivery_cost`,
`max_order_quantity` (more than this in one order rules it out) and
`shipping_mode`; list a vendor once per way of shipping. The order in Business
Central does not carry the shipping mode, so the proposal asks you to tell the
vendor. In a container the file must be mounted, for example as a Compose volume
or a Container Apps secret volume. Quantities are in the item's base unit and
each SKU appears once.

**Evaluate replenishment** (`POST /api/replenishment/evaluate`, approver only)
uses the latest saved snapshot, so load open PO lines first. For each planned
item:

- required = the larger of the item's reorder point and safety stock plus the
  larger of forecast demand and open sales orders, over the longest vendor lead
  time (catalog alternatives do not count);
- available = company-wide stock + released and unreleased purchase orders due
  within that time;
- any shortfall, raised to the minimum order quantity and order multiple,
  becomes a pending proposal with the ranked vendor. Automated runs use no model
  apart from the optional [order check](#demand-order-check) and
  [supplier risk rating](#root-cause-and-policy-memory).

With `DEMAND_FORECAST_ENABLED=true` the [stock projection](#sales-forecast-and-stock-projection)
also says when stock runs out without a new order. Vendors that would arrive by
then are ranked first, followed by the least late; late ones are kept, never
dropped. The proposal lists each choice with its cost, arrival date, days too
late, units beyond the deficit, and the open sales orders that would ship late
with their value (order prices in your company currency).

**When being on time costs far more.** If the cheapest on-time choice costs more
than twice a late one, the late one is proposed and you must choose before
approving:

- **Cheaper but late**;
- **In time**;
- **Split**, offered when it saves money: only the units that would otherwise
  ship late come from the fast vendor and the rest from the cheap one. Approving
  it approves the first order and adds a second proposal for the rest, which you
  approve separately. Later runs do not replace that second proposal.

A model (`SOURCING_ADVICE_MODEL`, default `gpt-6-luna`) recommends one of the
choices and says why, from their costs and late orders. It cannot change a
figure. It is on by default; set `SUPPLY_ADVICE_ENABLED=false` (in Azure,
`supply_advice_enabled`) to switch it off.

**Delivery risk from reports.** On by default (`SUPPLIER_RISK_ENABLED`, in Azure
`supplier_risk_enabled`). Add a report on the dashboard and tag it with vendor
numbers; this uses [report summaries](#external-context-advisory).
A model picks low, medium or high for each tagged vendor and quotes the report.
Code checks the quote and the tag, adds 2, 5 or 10 days to that vendor's arrival
and lowers its reliability by 0.1, 0.2 or 0.3 (at most 0.3 together with lessons).
A report tagged with a shipping mode does not affect a vendor entry set to a
different one. Decision cards and
exception options do not use these figures yet.

An item is skipped, with a reason, if it is blocked or missing, uses a unit other
than the base unit, or has an open purchase line without an expected receipt
date. No new proposal is made while one is open for the SKU, or for
`REPLENISHMENT_REJECTION_COOLDOWN_DAYS` (default 7) after one is rejected. The
exception: if the shortage grows beyond a **pending** replenishment proposal, it
is marked `superseded` and replaced by a larger one. If an approved proposal or a
sent draft PO no longer covers demand, the dashboard shows a warning instead. An
abandoned draft purchase order still counts as incoming, so delete stale drafts;
the [data hygiene watchdog](#data-hygiene-watchdog) finds them.

Set `REPLENISHMENT_ENABLED=true` to sync and evaluate every
`REPLENISHMENT_INTERVAL_HOURS` (default 6, 1-24). It needs the read-only settings
below and, like all reads here, works only against the pinned sandbox. A slot is
attempted once; `GET /api/replenishment/status` and the dashboard show the last
result. The schedule only creates proposals. See
[sandbox dispatch](#sandbox-dispatch-and-recovery) for sending an approved one.

### Demand order check

Set `DEMAND_TRIAGE_ENABLED=true` (in Azure, `demand_triage_enabled`). Every
replenishment run then looks at the open sales orders within the lead time before
it saves a proposal:

| Flagged by code | When |
| --- | --- |
| Possible duplicate | two orders from one customer have the same quantity, and the same shipment date or external document number |
| Unusually large | one order is at least `LARGE_ORDER_WEEKS` (default 2) weeks of the item's `weekly_demand` and, with sales history, more than three usual selling weeks; needs a figure from the planning file or the [sales forecast](#sales-forecast-and-stock-projection) |

A model (`DEMAND_TRIAGE_MODEL`, default `gpt-6-luna`) classifies each one:

| Category | Adjusted quantity |
| --- | --- |
| Continuing demand (`sustained_market_surge`) | unchanged |
| One-off bulk order (`one_off_bulk_order`) | the order is covered on top of normal demand, so it does not use up the forecast |
| Possible mistake or duplicate (`anomaly_or_duplicate`) | the order is left out |

With a one-off order the reorder point is safety stock + the one-off quantity +
the larger of forecast lead-time demand and the other open orders. Without a
model, or if it fails, duplicates count as possible mistakes and large orders as
possibly one-off.

The proposal keeps the **standard** quantity, with every order counted as entered.
If the adjusted quantity differs, the approval queue shows both and you must
choose one to approve. When only the adjusted figure needs stock, the proposal
shows that one and says so. No order is changed in Business Central. If the
flagged orders change, a pending proposal is replaced, and an earlier rejection no
longer pauses replenishment for that item. Delay decision cards and the exception
strategist do not use this check.

The model receives customer numbers, order quantities, dates and external document
numbers, but no names, addresses or contact details. Each new set of flagged
orders is sent once.

### Sales forecast and stock projection

Set `DEMAND_FORECAST_ENABLED=true` (in Azure, `demand_forecast_enabled`). Both
parts are calculated by code; no model is used.

**Forecast.** Each sync reads `FORECAST_HISTORY_WEEKS` (default 26, 4-104) of
posted sales, net of returns, per item and week. With extension 1.5 published and
`BC_PLANNING_API_ENABLED=true` they are kept per location; otherwise the item
ledger gives company totals. Complete weeks since the first sale are smoothed with
exponential smoothing, after capping any week above three times the usual selling
week, so a one-off bulk sale does not raise later weeks. At least four weeks are
needed.

An item without a `weekly_demand` in the planning file, including every item
planned from its BC card, is then planned on the forecast, rounded up. This
**changes proposal quantities**. A planning-file figure still wins. Replenishment
nets company-wide, so per-location forecasts are shown in the proposal data but
do not change quantities.

**Projection.** Proposals, delay impact, decision cards and delay exceptions show
stock day by day over the lead time: on hand, plus open receipts on their latest
expected date (the carrier's for a late, verified shipment), less open sales
orders and the forecast. Orders use up their week's forecast, so the two are not
added; one-off orders are. Each shortfall below safety stock is labelled:

| Label | Meaning |
| --- | --- |
| Temporary gap | later supply lifts stock back to safety stock, so only the gap needs covering |
| Structural shortfall | stock does not recover within the period, so more has to be ordered |

The projection is advice: proposal quantities still use the reorder point with
Business Central's expected dates. Reservations are not subtracted separately,
because the open orders are already counted.

### Forecast increases from evidence

Set `DEMAND_SCENARIOS_ENABLED=true` (in Azure, `demand_scenarios_enabled`) with a
[model service](#models). On each replenishment run, items with forecast demand
get temporary increases proposed from:

| Evidence | Applies to | Latest day it can cover |
| --- | --- | --- |
| Severe or extreme weather forecast | any item the model judges affected | the forecast day |
| Search-interest jump | the item the keyword is mapped to | 14 days ahead |
| Uploaded report tagged with the item | that item | the report's expiry, at most 90 days |

The model (`DEMAND_SCENARIO_MODEL`, default `gpt-6-luna`) only picks **low**,
**medium** or **high** (+5%, +10% or +20%), the days, and a quote. Code keeps an
increase only if the quote is in the cited evidence, limits its days, applies the
largest increase per day rather than adding them, and raises forecast demand only,
never safety stock or orders. Nothing is lowered.

The proposal keeps its base quantity. The approval queue shows the evidence and a
tick box, **Include the forecast increase**, with the higher quantity. If only the
higher figure needs stock, the proposal says so and approving requires the tick;
rejecting it does not pause replenishment. The model is asked once for each set of
evidence; decision cards and the exception strategist do not use these increases.

Upload a report with its item numbers, for example in the API's `/docs`:

```json
{
  "source": "Regional retail bulletin",
  "observed_at": "2026-12-24T09:00:00+01:00",
  "expires_at": "2027-01-10T00:00:00+01:00",
  "text": "Retailers expect a heatwave promotion from 2 January.",
  "approved_and_sanitized": true,
  "item_numbers": ["1000"]
}
```

Reports are accepted unless `EXTERNAL_CONTEXT_LLM_ENABLED=false`, and only their
quoted sentences count as evidence. Weather and trend evidence need
[external context](#external-context-advisory) with OpenWeather and Apify keys.

### Business Central change notifications

Set `BC_WEBHOOKS_ENABLED=true` to evaluate soon after Business Central changes,
instead of waiting for the schedule:

1. The API subscribes to `items`, `itemLedgerEntries`, `salesOrders` and
   `purchaseOrders` with the read identity, and renews each subscription before
   its three-day expiry.
2. Business Central calls `POST /api/bc-webhooks`. A notification is accepted
   only with the configured client state, and publishes a small event to
   `inventory-events`.
3. The API consumes the event, waits 5 seconds for related changes, then runs
   the same sync and evaluation as the schedule. All planned items are evaluated
   from one complete snapshot.

A notification only says that something changed; quantities are always read
again. There is at most one change-triggered run per minute, and a failed run is
not retried, so keep `REPLENISHMENT_ENABLED=true` as the safety net. Business
Central itself sends notifications about 30 seconds after a change, so expect
about a minute before a proposal appears, not seconds. A change that removes a
shortage does not withdraw a proposal that is already pending. Each run saves a
snapshot; see [snapshot retention](#snapshot-retention).

`BC_WEBHOOK_URL` must be the public HTTPS address of the endpoint and
`BC_WEBHOOK_CLIENT_STATE` a long random secret. A local app cannot receive
notifications without a public tunnel. In Azure, store the secret in Key Vault
and set `bc_webhook_client_state_secret_name`; Terraform sets the other two.
Subscription failures appear in the API log as
`Could not maintain Business Central webhook subscriptions`.

### Snapshot retention

After each saved snapshot, those older than `SNAPSHOT_RETENTION_DAYS` (default
7, 1-365, and never less than `ALLOCATION_MAX_AGE_HOURS`) are deleted, along
with replenishment run records of that age. These are always kept: the newest
snapshot per company, snapshots that manifest lines were verified against, those
behind pending or approved proposals, and the last run record. Deletion is
permanent; restoring needs a database backup.

### Root-cause and policy memory

Set `POLICY_MEMORY_ENABLED=true` (in Azure, `policy_memory_enabled`). The app then
learns from what approvers do:

- **Rejection:** the approval queue asks for an optional reason.
- **Edit before release:** each draft PO the app creates is read from Business
  Central every ten minutes until it is released. Its vendor, quantity and unit
  price are compared with the proposal, and its expected date with the draft as
  Business Central first created it.
- **Deleted draft:** counted as a rejection if the draft was seen within the hour
  before. Otherwise it may have been posted while the app was not watching, so
  nothing is learned.

Code works out what changed and words every lesson. A cut or date that matches a
[supplier confirmation](#vendor-confirmation-check) is put down to the vendor, not
the approver. A lesson counts the actions behind it, and an order released
unchanged counts against a cap or vendor switch it contradicts; once outweighed it
is no longer used. With a model (`POLICY_CRITIC_MODEL`, default `gpt-6-luna`), each
rejection or edit also gets a likely root cause, shown to people only, and a
rejection note can add a lesson if the model quotes the note exactly. Notes are sent
to the model service, so keep personal details out of them.

Active lessons about an item or its vendors are given as context to:

| Reader | Effect |
| --- | --- |
| Allocation & Sourcing | the risk rating may lower a vendor's reliability (by at most 0.3) using lessons about that vendor. This adds a model call to automated replenishment |
| Orchestrator planner | read with the objective of a manual supervisor run |
| Exception strategist | weighed when ranking the options |
| Approvers | shown on proposals and exception cards |

Lessons never change quantities, prices, planning data or Business Central; a
recorded quantity cap is advice, not a limit. The **Policy memory** panel on the
dashboard lists lessons and recent actions, and lets an approver retract or
restore a lesson. The existing rejection cooldown still applies.

### Read-only sandbox purchase orders

The dashboard's **Load open PO lines** button calls
`POST /api/sandbox/purchase-order-snapshots`, which reads item lines from
Business Central API v2.0 and saves a complete successful read. The existing
`GET /api/sandbox/open-purchase-orders` performs a read without saving it;
`GET /api/sandbox/purchase-order-snapshots/latest` retrieves the latest saved
snapshot for the configured tenant, environment and company. All three require
the `PurchaseOrder.Approver` role when authentication
is enabled. This reader is disabled by default and does not use or change the
draft dispatch write flags.

To enable it, provision a **separate** Entra application with only the required
Business Central read permissions (purchase orders, and items and sales orders
for delay impact) and register it in the target company.
Supply `BC_READ_CLIENT_ID` and `BC_READ_CLIENT_SECRET` through secure
configuration, and set `BC_READ_ENABLED=true`. The reader uses `BC_TENANT_ID`,
`BC_COMPANY_ID` and `BC_ENVIRONMENT` for the target; it refuses to reuse
`BC_CLIENT_ID` when that purchasing identity is configured. The credentials
for the existing separate sandbox verifier must also be configured.

Every live BC read verifies the repository's pinned target is an active sandbox via
the Business Central Admin Center before accessing PO data. This requires the
powerful verifier permissions described below; the read-only application's
permissions do not grant them. An environment name alone does not prove a
sandbox. This implementation cannot read another target without changing the
approved sandbox verification policy.

The result contains item lines from API orders with status `Open` that still have
a line with less received than ordered, including the fully received lines of
those orders. The API's `fullyReceived` and `fullyShipped` header flags are not
used: they were observed as true on unreleased orders with nothing received or
shipped. It shows ordered and received quantities separately without deriving
outstanding quantities. Location and variant IDs may be unset. The reader
follows BC pagination, rejects unsafe or repeated links, and fails rather than
returning a partial result if a page or validation fails. Reads span multiple
requests and are not an atomic snapshot. The reader does not match results to
shipments, weather or trends, and they do not alter agent decisions. No live BC
read is made until an authorized user requests it or scheduled replenishment is
enabled.
The sync also reads item stock, unshipped sales lines and unreleased purchase
orders for the items on open purchase lines and in the planning file. If that
part fails, the purchase lines are still saved and `demand_error` states why.
Saved snapshots include their retrieval time and BC header and line ETags when
provided; missing ETags remain null. Each successful synchronization creates a
new database snapshot, including empty results. Failed reads do not replace or
return an earlier snapshot as a successful read. Snapshots are retained until
removed under the deployment's data-retention policy; no automatic cleanup is
implemented. The standard API does not expose a verified outstanding-quantity
field; the reader saves none, and delay impact derives ordered minus received.

To summarize an unstructured report, an approver must first sanitize it and
explicitly authorize sending it to the configured [model service](#models). Report
summaries are on by default (`EXTERNAL_CONTEXT_LLM_ENABLED`, in Azure
`external_context_llm_enabled`). Use **Add a report** on the dashboard or
submit `POST /api/external-context/reports` with `source`, timezone-aware
`observed_at` and `expires_at`, `text`, and
`approved_and_sanitized: true`. Optional `item_numbers` allow
[forecast increases](#forecast-increases-from-evidence), and `vendor_numbers` (with
`shipping_mode`) [delivery risk](#replenishment-from-business-central). Optional
`EXTERNAL_CONTEXT_LLM_MODEL` defaults
to `gpt-6-luna`. The API does not sanitize text or independently verify
approval: the approver is responsible for both. It stores the model result,
including evidence excerpts, but not the full report. Summaries and extracted
facts are unverified and advisory even when the quoted evidence is present.

## Business Central (ERP)

`agents/tools/business_central.py` is the ERP adapter used by the guarded API dispatcher. It creates **Draft** purchase orders through the Business Central API v2.0 (`purchaseOrders` and `purchaseOrderLines`) using Entra client-credentials; it never releases or posts a PO. The procurement node prepares proposals and email text only. It cannot dispatch an ERP order, send email, or check acknowledgements, even if the workflow state says `po_approved`.

For sandbox preparation, create or select a Business Central sandbox and company, and register an Entra app for service-to-service authentication. Grant the appropriate Business Central application permission and admin consent, then register the application in the sandbox's **Microsoft Entra applications** page with a least-privilege permission set. Configure `BC_TENANT_ID`, `BC_CLIENT_ID`, `BC_COMPANY_ID`, `BC_ENVIRONMENT` (the sandbox environment name) and `BC_LOCAL_CURRENCY`; supply `BC_CLIENT_SECRET` through Key Vault rather than source control. See [Microsoft's service-to-service authentication guidance](https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/administration/automation-apis-using-s2s-authentication). Setting the environment name alone does not enforce that it is a sandbox: verify the actual target before testing. Keep both write flags disabled until the separate test and approval steps.

### Sandbox dispatch and recovery

Approval creates a durable **held** handoff, not a Business Central order.
The API database identity must be able to create the handoff, attempt,
reconciliation, and recovery tables at startup. Existing approved proposals
are not automatically backfilled.

Dispatch is a separate, authenticated approver action. It requires valid
Business Central configuration, `BC_WRITES_ENABLED=true` and
`BC_DISPATCH_ENABLED=true`. Standard proposals also require
`BC_STANDARD_DISPATCH_ENABLED=true`; all three flags default to false.
Standard proposals are also refused unless `BC_PRODUCTION_TENANT_ID`,
`BC_PRODUCTION_ENVIRONMENT` and `BC_PRODUCTION_COMPANY_ID` are all set and match
`BC_TENANT_ID`, `BC_ENVIRONMENT` and `BC_COMPANY_ID`. This is a configuration
interlock; it does not confirm the environment type with Microsoft.
`BC_ENVIRONMENT` has no default.
The **Run supervisor workflow** button uses demo data and its proposals are not
suitable for real orders.

**Replenishment proposals in the sandbox.** A proposal calculated from a snapshot
of the pinned sandbox can only be sent to that sandbox, never through standard
dispatch. It needs `BC_SANDBOX_DISPATCH_ENABLED=true` and
`BC_SANDBOX_REPLENISHMENT_DISPATCH_ENABLED=true` (default false) besides the
write and dispatch flags, sign-in, the purchasing identity and the verifier.
`BC_LOCAL_CURRENCY` must match the company currency; a mismatch with the
planning page's value is refused before anything is written. The approval queue
then shows **Send draft to Business Central sandbox**. The result is a Draft
order, never released or posted. Proposals older than your last BC changes are
not recalculated, so check the quantity before sending.

Set `SANDBOX_PROPOSALS_ENABLED=true` to offer a fixed test proposal for vendor `V00010` and item `1000`; it only works in a company that has them.
This deployment has it off, sends approved replenishment proposals to the sandbox, and keeps standard
dispatch disabled. Enabling flags permits eligible approvers to dispatch;
it does not send an order. Review the full Terraform plan and obtain business
approval before changing these settings.

`POST /api/sandbox/verify-target` checks the pinned configuration and confirms
the environment is an active sandbox via the Business Central Admin Center
API. It does not check company existence or purchasing permissions; dispatch
and recovery verify the target again. The verifier uses a **separate** Entra
application with `BC_SANDBOX_VERIFIER_CLIENT_ID` and
`BC_SANDBOX_VERIFIER_CLIENT_SECRET`. It requires the powerful
`AdminCenter.ReadWrite.All` permission and Business Central Admin Center
authorization; protect this identity and do not grant that permission to the
purchasing app. See [Admin Center API authentication](https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/administration/administration-center-api).
Create the verifier and purchasing secrets in Key Vault before applying
Terraform; `bc_sandbox_verifier` and `bc_purchasing_secret_name` configure
managed-identity references without storing those secret values in Terraform
state. See [terraform.tfvars.example](./infra/terraform/terraform.tfvars.example).

The dispatcher claims each attempt atomically. An uncertain or interrupted
attempt requires manual investigation in Business Central, including incomplete
headers and lines. **Do not retry or create a replacement until the outcome
is established.** For an eligible sandbox attempt with no known ERP ID, an
approver can record a no-order reconciliation after checking the company;
evidence is visible to queue readers. For an eligible attempt with a known ID,
an approver can complete an existing comment-only sandbox draft. Recovery
verifies the draft and reads it back, never creates a new header or releases,
posts, or deletes the order. The operator must coordinate exclusive access:
the API cannot lock Business Central against other editors. Failed, interrupted,
or ambiguous recovery stays locked and must not be retried automatically.
The queue shows the draft number or a reconciliation warning; a browser-session
marker also prevents a repeat dispatch after an attempted request.

### Vendor confirmation check

Set `VENDOR_CONFIRMATION_ENABLED=true` and configure a [model service](#models) (in Azure,
`vendor_confirmation_enabled`). A proposal that has a draft PO in Business Central
then offers **Check vendor confirmation** in the approval queue: paste the
supplier's reply and it is compared with that draft as it is now, including any
edits made there.

A model (`VENDOR_CONFIRMATION_MODEL`, default `gpt-6-luna`) only extracts
quantity, price, currency, unit, minimum order quantity, dates and extra terms.
Code does the arithmetic and the comparison. A value is ignored unless its quote
is literally in the pasted text and the value appears in that quote, and you are
told to compare it by hand. **This does not prove the value was read correctly**:
the model can pick the wrong number from the right sentence, or miss a condition.
Read the confirmation before releasing the order.

The pasted text is sent to the model service, so remove personal details first and check
that your agreements allow it. The app stores the findings and short quotes, not
the whole text. Nothing is written to Business Central.

### Supplier negotiation

The negotiation agent watches a dedicated purchasing mailbox with Microsoft Graph
for replies about draft purchase orders the app created, and prepares two
counter-offers for one click.

1. **Triage** (every `NEGOTIATION_POLL_SECONDS`, default 120). A message is kept
   only if it names an order's Business Central number or app reference. It is
   analysed only if it comes from the address on the vendor card, or the same
   company domain; free-mail domains need the exact address. Others are shown for
   a person. A newer reply replaces the options of earlier ones.
2. **Read.** The model (`NEGOTIATION_MODEL`, default `gpt-6-luna`) extracts the
   shipments, any surcharge and any new price from the new part of the reply. Each
   figure needs a quote that is literally in the email, otherwise a person has to
   read it. Code turns words such as "Tuesday" or "next month" into the earliest
   day they can mean, and adds `NEGOTIATION_TRANSIT_DAYS` (default 3) to shipping
   dates.
3. **Simulate.** The delay netting shows which customer sales orders each
   schedule breaks, compared with the draft as it is.
4. **Counter.** Code writes option **A** (accept, paying a surcharge only for the
   units that orders need) and **B** (counter at the quoted price, asking for the
   date the first order needs; its draft lines keep the supplier's dates until
   they agree), each with draft order lines and an email. Units
   the supplier did not confirm stay on the order and are asked about. The model
   recommends one; if it fails, fixed rules do.
5. **Approve.** The approval queue shows both, and the email can be edited. One
   click checks that the draft is unchanged, rewrites its item lines, verifies
   them and sends the email to the vendor card address. If the draft changed, it
   is analysed again. Nothing is retried automatically.

Settings: `NEGOTIATION_ENABLED=true`, `PURCHASING_MAILBOX`, `GRAPH_CLIENT_ID`,
`GRAPH_CLIENT_SECRET` (`GRAPH_TENANT_ID` defaults to `BC_TENANT_ID`) and a
[model service](#models). Sending needs `NEGOTIATION_SEND_ENABLED=true`; without
it the click updates the draft and you send the text yourself. Changing a draft
also needs authentication and every [sandbox sending](#sandbox-dispatch-and-recovery)
switch.

Register an app with the **Mail.Read** and **Mail.Send** application permissions
and limit it to the purchasing mailbox with Exchange Online
[RBAC for Applications](https://learn.microsoft.com/exchange/permissions-exo/application-rbac);
without that limit it could read and send as any mailbox. The read app needs
access to vendor cards. Supplier emails are sent to the model service and kept in
the database until the case is closed. In Azure, set `negotiation_mail`.

### Data hygiene watchdog

Set `HYGIENE_ENABLED=true` (in Azure, `hygiene_enabled`) to check every
`HYGIENE_INTERVAL_HOURS` (default 24, 1-168). **Check now** on the dashboard runs
the same checks at any time.

| Check | Found when | Proposed |
| --- | --- | --- |
| Stale draft | a draft purchase order has had no activity for `STALE_DRAFT_DAYS` (default 14), or is over a week past its expected date and idle for a week | delete it, ask the supplier or keep it; release it if the supplier already confirmed |
| `unit_mismatch` | a manifest line is in a unit other than the order's | an `ALLOCATION_UOM_ALIASES` value, a corrected manifest, or ask the supplier |
| `carrier_unmapped` | a tracked carrier code has no AfterShip slug | a `SHIPMENT_CARRIER_SLUGS` value, a corrected manifest, or ask the supplier |
| Stuck operation | a purchase order send is unfinished after a day, the last three replenishment runs failed, or a supplier reply has waited two days | handle it in the app |

Activity means a change to the draft in Business Central, or an approval, send,
supplier confirmation or reply recorded by the app. Each stale draft shows how
many units of shortage it hides by counting as incoming.

Code finds each problem and builds every candidate fix, including the exact
values. With a model (`HYGIENE_MODEL`, default `gpt-6-luna`), it picks one and
explains why; without one, the first candidate is shown. It sees only new or
changed findings, at most 20 a run, including their order, vendor and quantity
figures and manifest tracking numbers.

The watchdog never changes Business Central or the configuration: delete or
release drafts yourself, and set the proposed variable and restart the API. A
unit alias applies to every item, so one is proposed only when the two codes mean
the same amount for every item on an open order that has both. The one action in
the app is **Submit as next revision**, which submits a corrected
[manifest](#shipment-manifests-allocation-claims) and validates it again. A
dismissed finding stays hidden for 30 days unless its figures change.

It needs the read-only [Business Central settings](#replenishment-from-business-central).
Unit conversions also need version 1.3 of the extension published and
`BC_PLANNING_API_ENABLED=true`. With `AFTERSHIP_API_KEY` set, carrier slugs are
looked up from existing trackings (Terraform does not set this key). The panel
lists anything that could not be checked.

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
[Business Central (ERP)](#business-central-erp).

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
docs/                      Solution architecture diagram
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
