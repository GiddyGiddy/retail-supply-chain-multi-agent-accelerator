"""The README's agent diagram, built from the graph so the two cannot drift apart.

Print it from the repository root with: python -m docs.agent_diagram
"""

from agents.graph.registry import agent_catalog
from agents.graph.workflow import supply_chain_graph
from agents.orchestrator.node import ROUTING_ORDER

# The graph knows how work is routed, not where it comes from or what people do with it.
BEFORE_GRAPH = (
    'BC["Business Central"]',
    'IN["Manifests and outside sources"]',
    'TRIG["API requests and background loops"]',
    "BC --> TRIG",
    "IN --> TRIG",
    "TRIG --> orchestrator",
)
AFTER_GRAPH = (
    "procurement_vendor --> human_approval_hold",
    'human_approval_hold -->|"draft orders"| BC',
    "human_approval_hold --> policy_memory",
    'policy_memory -. "lessons" .-> orchestrator',
    'policy_memory -. "lessons" .-> allocation_sourcing',
)


def mermaid() -> str:
    graph = supply_chain_graph.get_graph()
    names = {agent["id"]: agent["name"] for agent in agent_catalog()}
    unlisted = set(graph.nodes) - set(names) - {"__start__", "__end__", "prepare_run", "human_approval_hold"}
    if unlisted:
        raise ValueError(f"Graph nodes without an entry in the agent catalog: {sorted(unlisted)}")
    routed = {edge.target for edge in graph.edges if edge.source == "orchestrator"}

    lines = [*BEFORE_GRAPH, *(f'{node}["{name}"]' for node, name in names.items() if node in graph.nodes)]
    lines.append('human_approval_hold{"You approve"}')
    for node in names:
        if node not in routed:
            continue
        label = f'|"plan step {ROUTING_ORDER.index(node) + 1}"|' if node in ROUTING_ORDER else ""
        lines.append(f"orchestrator <-->{label} {node}")
    if "human_approval_hold" in routed:
        lines.append('orchestrator -->|"when review is needed"| human_approval_hold')
    lines.extend(AFTER_GRAPH)
    return "\n".join(["flowchart TD", *(f"    {line}" for line in lines)])


if __name__ == "__main__":
    print(mermaid())
