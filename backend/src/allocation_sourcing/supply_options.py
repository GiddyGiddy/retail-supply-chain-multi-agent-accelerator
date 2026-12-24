"""What each supply choice means for customer orders, the split order and the model's advice.

Code computes every figure from the open sales orders; the model only picks a choice and explains.
"""

import math
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from agents.allocation_sourcing.advice import Advice, advise_choice
from agents.guardrails.deterministic import requires_escalated_review
from agents.llm import feature_on
from src import model_answers
from src.allocation_sourcing.transfer_advice import PRIORITY_RANK
from src.integrations.business_central_reader import SalesLineView
from src.models import Approval
from src.netting import ZERO, Demand, allocate
from src.orchestrator.decision_cards import purchase_proposal
from src.planning import PlanningItem, PlanningVendor

MAX_ORDERS = 10
_ORDER_KEYS = (
    "strategy", "source_id", "unit_cost", "lead_time_days", "shipping_mode", "arrives", "days_late", "risk_days", "risk",
)


def advice_enabled() -> bool:
    return feature_on("SUPPLY_ADVICE_ENABLED")


class Orders:
    """The item's open sales orders against the stock and receipts already there."""

    def __init__(
        self, on_hand: Decimal, receipts: list[tuple[date, Decimal]], demand: list[Demand],
        sales: list[SalesLineView], priority: dict[str, str], currency: str, today: date,
    ):
        self.on_hand, self.receipts, self.demand, self.priority, self.today = (
            on_hand, receipts, demand, priority, today,
        )
        # Prices in another currency are left out rather than added up as if they were the same.
        self.prices = {
            (line.order_number, line.sequence): line.unit_price for line in sales
            if line.unit_price is not None and (line.currency_code or currency) == currency
        }

    def arrival(self, choice: dict[str, Any]) -> date:
        if choice.get("arrives"):
            return date.fromisoformat(choice["arrives"])
        return self.today + timedelta(days=math.ceil(choice["lead_time_days"] + choice.get("risk_days", 0)))

    def late(self, *choices: dict[str, Any]) -> dict[str, Any]:
        """Order lines still short on their due date once these orders have arrived."""
        arrivals = [(self.arrival(choice), Decimal(choice["quantity"])) for choice in choices]
        served = allocate(
            self.on_hand, [*self.receipts, *arrivals], self.demand,
            lambda line: PRIORITY_RANK.get(self.priority.get(line.order_number), 1),
        )
        rows, units, value = [], ZERO, Decimal(0)
        for line, (short, covered) in zip(self.demand, served):
            if short <= 0:
                continue
            price = self.prices.get((line.order_number, line.line_no))
            units += short
            value = None if value is None or price is None else value + price * short
            rows.append({
                "order_number": line.order_number, "units": f"{short.normalize():f}", "due": line.due.isoformat(),
                "covered": covered.isoformat() if covered else None,
                "priority": self.priority.get(line.order_number, "normal"),
                "value": None if price is None else float(round(price * short, 2)),
            })
        return {
            "late_units": float(units), "late_value": None if value is None else float(round(value, 2)),
            "late_orders": rows[:MAX_ORDERS],
        }


def _terms(item: PlanningItem, choice: dict[str, Any]) -> PlanningVendor | None:
    return next((
        vendor for vendor in item.vendors
        if vendor.vendor_id == choice["source_id"] and vendor.shipping_mode == choice.get("shipping_mode")
    ), None)


def _part(choice: dict[str, Any], vendor: PlanningVendor, needed: Decimal) -> dict[str, Any] | None:
    quantity = max(math.ceil(needed), vendor.min_order_quantity)
    quantity = math.ceil(quantity / vendor.order_multiple) * vendor.order_multiple
    if vendor.max_order_quantity is not None and quantity > vendor.max_order_quantity:
        return None
    total = round(quantity * vendor.unit_cost + vendor.delivery_cost, 2)
    return {**{key: choice.get(key) for key in _ORDER_KEYS}, "quantity": quantity, "total_cost": total}


def _split(analysis: dict[str, Any], guard: dict[str, Any], item: PlanningItem, orders: Orders) -> dict | None:
    """Order only the late units from the fast vendor and the rest from the cheap one, if that saves."""
    fast, slow = guard["on_time"], analysis["ranking"][0]
    urgent = Decimal(str(slow["late_units"]))
    fast_terms, slow_terms = _terms(item, fast), _terms(item, slow)
    if urgent <= 0 or fast_terms is None or slow_terms is None:
        return None
    first = _part(fast, fast_terms, urgent)
    if first is None or first["quantity"] >= fast["quantity"] or analysis["deficit"] <= first["quantity"]:
        return None
    rest = _part(slow, slow_terms, Decimal(analysis["deficit"] - first["quantity"]))
    if rest is None or first["total_cost"] + rest["total_cost"] >= fast["total_cost"]:
        return None
    return {
        "first": first, "rest": rest, "total_cost": round(first["total_cost"] + rest["total_cost"], 2),
        **orders.late(first, rest),
    }


def annotate(proposal: dict[str, Any], item: PlanningItem, orders: Orders) -> None:
    """Add each choice's late orders, and the split order where there is a choice to make."""
    analysis = proposal.get("sourcing_analysis") or {}
    if not analysis.get("ranking"):
        return
    guard = analysis.get("cost_guard")
    for choice in [*analysis["ranking"], *([guard["on_time"]] if guard else [])]:
        choice.update(orders.late(choice))
    if guard and (split := _split(analysis, guard, item, orders)):
        guard["split"] = split


def add_advice(db: Session, proposal: dict[str, Any], lessons: list[dict[str, Any]]) -> None:
    """The model's recommendation between the choices; asked once per set of figures."""
    analysis = proposal.get("sourcing_analysis") or {}
    guard = analysis.get("cost_guard")
    if not advice_enabled() or not guard:
        return
    choices = {"proposed": analysis["ranking"][0], "on_time": guard["on_time"]}
    if guard.get("split"):
        choices["split"] = guard["split"]
    # One that costs more than another without keeping more units on time is not worth advising.
    worth = {
        key: choice for key, choice in choices.items()
        if not any(
            other["total_cost"] < choice["total_cost"] and other["late_units"] <= choice["late_units"]
            for other in choices.values()
        )
    }
    if len(worth) < 2:
        return
    fields = ("source_id", "quantity", "total_cost", "arrives", "days_late", "late_units", "late_value", "late_orders")
    facts = {
        "item": proposal["sku"], "currency": proposal.get("cost_currency"), "stock_runs_out": analysis.get("needed_by"),
        "choices": [
            {
                "key": key, "extra_cost": round(choice["total_cost"] - choices["proposed"]["total_cost"], 2),
                **{name: value for name, value in choice.items() if name in fields or name in ("first", "rest")},
            }
            for key, choice in worth.items()
        ],
        "policy_lessons": lessons,
    }
    key = model_answers.key("supply-advice", proposal["sku"], facts["choices"])
    saved = model_answers.saved(db, key)
    if saved is None:
        advice = advise_choice(facts)
        if advice is None:
            return
        saved = advice.model_dump()
        model_answers.save(db, key, saved)
    advice = Advice.model_validate(saved)
    if advice.recommended in worth:
        guard["advice"] = advice.model_dump()


def split_orders(approval_id: str, payload: dict[str, Any]) -> tuple[dict[str, Any], Approval]:
    """The payload to approve for the urgent part, and the pending proposal for the rest."""
    split = payload["sourcing_analysis"]["cost_guard"]["split"]
    unit, currency = payload.get("unit_of_measure") or "units", payload.get("cost_currency") or "USD"

    def order(part: dict[str, Any], reason: str, extra: dict[str, Any]) -> Approval:
        buy = {
            "quantity": part["quantity"], "unit_cost": part["unit_cost"], "vendor_id": part["source_id"],
            "currency": currency, "lead_time_days": part["lead_time_days"], "shipping_mode": part["shipping_mode"],
            "over_limit": requires_escalated_review(part["total_cost"]),
        }
        return purchase_proposal(
            payload["sku"], unit, buy, title=f"Split order: {payload['sku']}", reason=reason,
            snapshot_id=payload["planning_snapshot_id"], extra=extra,
        )

    first = order(split["first"], "the urgent part of a split order.", {})
    rest = order(split["rest"], "the rest of a split order; it needs its own approval.", {
        "split_of": approval_id, "split_first_quantity": split["first"]["quantity"],
    })
    # The proposed order's documents and email no longer describe what is being approved.
    stale = ("supply_alternative", "po_payload_json", "po_payload_xml", "po_edi_850", "vendor_email")
    kept = {key: value for key, value in payload.items() if key not in stale}
    order_fields = {key: value for key, value in first.payload.items() if key != "sourcing_analysis"}
    return {**kept, **order_fields, "title": payload["title"]}, rest
