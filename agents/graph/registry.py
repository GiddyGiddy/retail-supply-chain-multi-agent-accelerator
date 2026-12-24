"""The seven agents shown to people, each with its jobs and how each job runs right now.

Each id is a node of the graph in workflow.py; the jobs' code lives in their own modules.
"""

from typing import NamedTuple

from agents.llm import feature_on, llm_configured


class Job(NamedTuple):
    name: str
    model: bool = False  # can call the model
    needs_model: bool = False  # does nothing without one, rather than falling back to rules
    flags: tuple[str, ...] = ()  # environment switches that must all be "true"


class AgentProfile(NamedTuple):
    id: str
    name: str
    responsibility: str
    jobs: tuple[Job, ...]


AGENT_CATALOG: tuple[AgentProfile, ...] = (
    AgentProfile(
        "orchestrator", "Supervisor / Orchestrator",
        "Plans and routes work, and weighs the ways to handle a shortage or exception.",
        (
            Job("Planning and routing (model on the demo run only)", model=True),
            Job("Exception strategist", model=True, flags=("EXCEPTION_STRATEGY_ENABLED",)),
            Job("Supply risk questions", model=True, needs_model=True, flags=("SUPERVISOR_QUESTIONS_ENABLED",)),
            Job("Delay decision cards"),
        ),
    ),
    AgentProfile(
        "demand_inventory", "Demand & Inventory", "Compares stock and incoming supply with demand.",
        (
            Job("Order triage", model=True, flags=("DEMAND_TRIAGE_ENABLED",)),
            Job("Shortage calculation"),
            Job("Delay impact"),
            Job("Demand spike detection", flags=("EXCEPTION_STRATEGY_ENABLED", "BC_WEBHOOKS_ENABLED")),
            Job(
                "Order priority for late stock", model=True, needs_model=True,
                flags=("ORDER_PRIORITY_ENABLED", "EXCEPTION_STRATEGY_ENABLED"),
            ),
            Job("Stockout brief", model=True, flags=("STOCKOUT_BRIEF_ENABLED",)),
            Job("Sales forecast and stock projection", flags=("DEMAND_FORECAST_ENABLED",)),
            Job(
                "Forecast increases from evidence", model=True, needs_model=True,
                flags=("DEMAND_SCENARIOS_ENABLED",),
            ),
        ),
    ),
    AgentProfile(
        "allocation_sourcing", "Allocation & Sourcing", "Decides where the missing units should come from.",
        (
            Job("Vendor and transfer ranking"),
            Job("Supplier risk rating", model=True),
            Job("Delivery risk from reports", model=True, needs_model=True, flags=("SUPPLIER_RISK_ENABLED",)),
            Job("Advice on supply choices", model=True, needs_model=True, flags=("SUPPLY_ADVICE_ENABLED",)),
            Job("Transfer advice between locations", flags=("BC_LOCATION_PLANNING_ENABLED",)),
        ),
    ),
    AgentProfile(
        "procurement_vendor", "Procurement & Vendor", "Prepares orders and handles what suppliers reply.",
        (
            Job("Draft order and supplier email (model on the demo run only)", model=True),
            Job("Vendor confirmation check", model=True, needs_model=True, flags=("VENDOR_CONFIRMATION_ENABLED",)),
            Job("Supplier negotiation", model=True, flags=("NEGOTIATION_ENABLED",)),
        ),
    ),
    AgentProfile(
        "external_context", "External Context & Risk",
        "Collects outside signals. They change an order only when a person includes a forecast increase.",
        (
            Job("Weather, trends and shipment tracking", flags=("EXTERNAL_CONTEXT_ENABLED",)),
            Job("Report summaries", model=True, needs_model=True, flags=("EXTERNAL_CONTEXT_LLM_ENABLED",)),
        ),
    ),
    AgentProfile(
        "data_quality", "Data Quality", "Keeps the data that planning relies on usable.",
        (
            Job("Packing list reading", model=True, needs_model=True, flags=("PACKING_LIST_EXTRACTION_ENABLED",)),
            Job("Manifest verification"),
            Job("Data hygiene checks", model=True),
        ),
    ),
    AgentProfile(
        "policy_memory", "Policy Memory", "Learns from what approvers reject or change.",
        (
            Job("Lessons from rejections and edits", flags=("POLICY_MEMORY_ENABLED",)),
            Job("Root cause review", model=True, needs_model=True, flags=("POLICY_MEMORY_ENABLED",)),
        ),
    ),
)


def _mode(job: Job, llm: bool) -> str:
    switched_off = not all(feature_on(flag) for flag in job.flags)
    if switched_off or (job.needs_model and not llm):
        return "off"
    if not job.model:
        return "deterministic"
    return "llm" if llm else "deterministic_fallback"


def agent_catalog() -> list[dict]:
    llm = llm_configured()
    return [
        {
            "id": agent.id, "name": agent.name, "responsibility": agent.responsibility,
            "functions": [{"name": job.name, "mode": _mode(job, llm)} for job in agent.jobs],
        }
        for agent in AGENT_CATALOG
    ]
