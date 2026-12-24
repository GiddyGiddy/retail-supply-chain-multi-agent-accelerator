"""A short explanation on delay cards and replenishment proposals of why stock runs short."""

import os
from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy.orm import Session

from agents.demand_inventory.stockout_brief import PLACEHOLDER, write
from src import model_answers


def enabled() -> bool:
    return os.getenv("STOCKOUT_BRIEF_ENABLED", "").strip().lower() == "true"


@dataclass
class Trace:
    """The calculated facts, a plain sentence stating them and the names a brief must use."""

    facts: dict[str, str]
    template: str
    required: list[str]

    @property
    def signature(self) -> str:
        return model_answers.key("brief", self.facts, self.template)

    def fill(self, text: str, source: str) -> dict[str, str]:
        return {"text": PLACEHOLDER.sub(lambda match: self.facts[match[1]], text), "source": source}


def card_trace(item: str, content: dict[str, Any]) -> Trace:
    facts = {
        "item": item, "unit": content["unit"], "short": content["short_quantity"],
        "first_short_date": content["first_short_date"],
    }
    template = "{item} runs {short} {unit} short from {first_short_date}"
    template += "" if content["company_wide"] else " at a location"
    late = content["late_lines"]
    if late:
        line = max(late, key=lambda row: row["revised"])
        facts.update(
            po_number=line["po_number"], shipment=line["shipment"], expected=line["expected"],
            revised=line["revised"],
            slip_days=str((date.fromisoformat(line["revised"]) - date.fromisoformat(line["expected"])).days),
        )
        template += (
            " because purchase order {po_number} (shipment {shipment}) moved {slip_days} day(s), "
            "from {expected} to {revised}"
        )
        if len(late) > 1:
            facts["other_late_lines"] = str(len(late) - 1)
            template += ", with {other_late_lines} more late line(s)"
    template += "."
    if content["affected_orders"]:
        facts["orders"] = ", ".join(content["affected_orders"])
        template += " Affected sales orders: {orders}."
    if content["wait"]["covered_on"]:
        facts["covered_on"] = content["wait"]["covered_on"]
        template += " Stock is covered again on {covered_on}."
    else:
        template += " No open receipt covers it."
    return Trace(facts, template, ["item", "short", "first_short_date"])


def proposal_trace(proposal: dict[str, Any]) -> Trace | None:
    analysis = proposal.get("inventory_analysis")
    draft = proposal.get("po_draft")
    if not analysis or not draft:
        return None
    facts = {
        "item": proposal["sku"], "unit": proposal.get("unit_of_measure") or "units",
        "on_hand": str(analysis["on_hand"]), "incoming": str(analysis["incoming_due"]),
        "open_orders": str(analysis["committed_due"]), "forecast": str(analysis["lead_time_demand"]),
        "safety_stock": str(analysis["safety_stock"]), "reorder_point": str(analysis["reorder_point"]),
        "order_quantity": str(proposal["reorder_quantity"]), "vendor": proposal["selected_vendor_id"],
        "lead_days": f"{(proposal.get('sourcing_analysis') or {}).get('selected', {}).get('lead_time_days', 0):g}",
    }
    template = (
        "{item} has {on_hand} {unit} on hand and {incoming} due within {lead_days} days, below its reorder "
        "point of {reorder_point} (safety stock {safety_stock}, forecast demand {forecast}, open sales orders "
        "{open_orders}). The proposal orders {order_quantity} {unit} from {vendor}"
    )
    if draft.get("requested_delivery_date"):
        facts["arrives"] = draft["requested_delivery_date"]
        template += ", expected {arrives}"
    return Trace(facts, template + ".", ["item", "order_quantity"])


def cached(db: Session, trace: Trace) -> dict[str, str]:
    """The model's brief if it has written one for these facts, otherwise the fixed wording."""
    saved = model_answers.saved(db, trace.signature)
    return trace.fill(saved["text"], "llm") if saved else trace.fill(trace.template, "rules")


def ask(trace: Trace) -> str | None:
    return write(trace.facts, trace.template, trace.required)
