"""The one graph of the system: a node per agent, entered by every trigger.

A replenishment run is planned by the Supervisor (orchestrator) and passes through Demand &
Inventory, Allocation & Sourcing and Procurement & Vendor. Any other trigger dispatches a job,
(run_agent_job), which the Supervisor routes to the node of the agent that owns it.

Each agent's code is in agents/<id>/.
"""

import inspect
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from langchain_core.runnables import RunnableLambda
from langgraph.graph import END, START, StateGraph

from agents.allocation_sourcing.node import allocate_sourcing
from agents.demand_inventory.node import assess_inventory
from agents.graph.state import SupplyChainState
from agents.orchestrator.node import (
    human_approval_hold,
    initialize_run,
    orchestrator_node,
    wrap_downstream,
)
from agents.procurement_vendor.node import build_proposal

T = TypeVar("T")

# Besides the Supervisor itself. The ids match the agent catalog in registry.py.
AGENT_NODES = (
    "demand_inventory", "allocation_sourcing", "procurement_vendor",
    "external_context", "data_quality", "policy_memory",
)


async def _context_job(state: SupplyChainState) -> SupplyChainState:
    result = state["job"]()
    if inspect.isawaitable(result):
        result = await result
    return {"job_result": result, "job_done": True}


builder = StateGraph(SupplyChainState)
builder.add_node("prepare_run", initialize_run)
builder.add_node("orchestrator", orchestrator_node)
builder.add_node("demand_inventory", wrap_downstream("demand_inventory", assess_inventory))
builder.add_node("allocation_sourcing", wrap_downstream("allocation_sourcing", allocate_sourcing))
builder.add_node("procurement_vendor", wrap_downstream("procurement_vendor", build_proposal))
# Weather, trends and tracking are collected asynchronously.
builder.add_node("external_context", RunnableLambda(wrap_downstream("external_context"), afunc=_context_job))
builder.add_node("data_quality", wrap_downstream("data_quality"))
builder.add_node("policy_memory", wrap_downstream("policy_memory"))
builder.add_node("human_approval_hold", human_approval_hold)
builder.add_edge(START, "prepare_run")
builder.add_edge("prepare_run", "orchestrator")
builder.add_conditional_edges(
    "orchestrator",
    lambda state: END if state["next_node"] == "end" else state["next_node"],
    {**{node: node for node in AGENT_NODES}, "human_approval_hold": "human_approval_hold", END: END},
)
for node in AGENT_NODES:
    builder.add_edge(node, "orchestrator")
builder.add_edge("human_approval_hold", END)
supply_chain_graph = builder.compile()


def _job_state(agent: str, job: Callable[[], Any]) -> SupplyChainState:
    if agent != "orchestrator" and agent not in AGENT_NODES:
        raise ValueError(f"Unknown agent: {agent}")
    return {"agent": agent, "job": job}


def run_agent_job(agent: str, job: Callable[[], T]) -> T:
    """Run a job through the graph in the agent's node; what it raises reaches the caller unchanged."""
    return supply_chain_graph.invoke(_job_state(agent, job)).get("job_result")


async def arun_agent_job(agent: str, job: Callable[[], Awaitable[T]]) -> T:
    """run_agent_job for the asynchronous External Context jobs."""
    state = await supply_chain_graph.ainvoke(_job_state(agent, job))
    return state.get("job_result")

DEMO_INPUTS: SupplyChainState = {
    "sku": "DEMO-COFFEE-001",
    "on_hand": 24,
    "weekly_demand": 42,
    "lead_time_days": 14,
    "warehouse_id": "DEMO-DC-01",
    "transfer_options": [
        {
            "source_warehouse_id": "DEMO-DC-02",
            "available_surplus": 10,
            "unit_cost": 4.0,
            "shipping_cost": 30.0,
            "lead_time_days": 2,
            "distance_miles": 100,
        }
    ],
    "vendor_options": [
        {
            "vendor_id": "DEMO-VENDOR-A",
            "approved": True,
            "approved_skus": ["DEMO-COFFEE-001"],
            "unit_cost": 3.5,
            "delivery_cost": 15.0,
            "lead_time_days": 7,
            "on_time_rate": 0.95,
        }
    ],
}


def run_supply_chain_workflow(
    command: str | None = None, *, external_context: dict | None = None, inputs: SupplyChainState | None = None,
    lessons: list[dict] | None = None,
) -> SupplyChainState:
    """Run the graph on the supplied facts, or on the built-in demo facts when none are given.

    lessons are what earlier approver decisions taught; agents read them as context only.
    """
    return supply_chain_graph.invoke(
        {
            "command": command or "Create a replenishment recommendation for the supplied inventory.",
            "external_context": external_context or {
                "status": "unavailable", "reason": "External context was not provided", "sources": []
            },
            **(DEMO_INPUTS if inputs is None else inputs),
            **({"policy_lessons": lessons} if lessons else {}),
        }
    )
