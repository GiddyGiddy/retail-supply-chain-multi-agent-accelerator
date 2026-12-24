"""Flag unusual sales orders before a proposal is made, and work out what changes without them.

Code finds unusually large orders and likely duplicates. The model says what each one is, or,
without a model, duplicates are treated as suspect and large orders as possibly one-off. The
result is a second set of workflow inputs; the proposal keeps the standard quantity and a
person chooses.
"""

import math
import os
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from sqlalchemy.orm import Session

from agents.demand_inventory.demand_triage import classify
from agents.graph.state import SupplyChainState
from src import model_answers
from src.orchestrator.exception_strategy import trend_anomalies, weather_anomalies
from src.demand_inventory.forecast import CAP_MULTIPLE
from src.integrations.business_central_reader import SalesLineView
from src.netting import dated

MAX_OTHER_ORDERS = 50
_LABELS = {
    "sustained_market_surge": "continuing demand",
    "one_off_bulk_order": "one-off bulk order",
    "anomaly_or_duplicate": "possible mistake or duplicate",
    None: "unusually large",
}


def enabled() -> bool:
    return os.getenv("DEMAND_TRIAGE_ENABLED", "").strip().lower() == "true"


def large_order_weeks() -> int:
    """An order this many weeks of forecast demand or more is unusual."""
    try:
        weeks = int(os.getenv("LARGE_ORDER_WEEKS", "2"))
    except ValueError:
        return 2
    return weeks if 1 <= weeks <= 52 else 2


@dataclass
class Findings:
    signature: str
    flags: list[dict[str, Any]]
    adjusted_facts: SupplyChainState
    excluded: set[str]
    one_off: set[str]


def _open_lines(sales: list[SalesLineView], sku: str, today: date, lead_days: int) -> list[tuple]:
    """(line, open quantity, due date) for what replenishment counts as committed within the lead time."""
    horizon = today + timedelta(days=lead_days)
    rows = []
    for line in sales:
        quantity = math.ceil(line.quantity - line.shipped_quantity)
        due = dated(line.shipment_date) or today
        if line.item_number == sku and quantity > 0 and due <= horizon:
            rows.append((line, quantity, due))
    return rows


def _orders(lines: list[tuple]) -> list[dict[str, Any]]:
    orders: dict[str, dict[str, Any]] = {}
    for line, quantity, due in lines:
        order = orders.setdefault(line.order_number, {
            "order_number": line.order_number, "customer_number": line.customer_number, "quantity": 0,
            "due": due, "order_date": dated(line.order_date),
            "requested_delivery_date": dated(line.requested_delivery_date),
            "external_document_number": line.external_document_number,
        })
        order["quantity"] += quantity
        order["due"] = min(order["due"], due)
    return sorted(orders.values(), key=lambda row: (row["order_date"] or date.max, row["order_number"]))


def _candidates(orders: list[dict[str, Any]], weekly_demand: int, usual_week: float) -> list[dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for index, later in enumerate(orders):
        for earlier in orders[:index]:
            same_reference = bool(later["external_document_number"]) and (
                later["external_document_number"] == earlier["external_document_number"]
            )
            if (
                earlier["order_number"] not in found
                and later["customer_number"] and later["customer_number"] == earlier["customer_number"]
                and later["quantity"] == earlier["quantity"] and (later["due"] == earlier["due"] or same_reference)
            ):
                found[later["order_number"]] = {
                    "id": f"duplicate:{later['order_number']}", "kind": "possible_duplicate",
                    "order_number": later["order_number"], "same_as": earlier["order_number"],
                    "quantity": later["quantity"],
                }
                break
    if weekly_demand > 0:
        for order in orders:
            # A slow seller's forecast can be under one unit a week, so an order also has to be far
            # above what a week with sales usually looks like.
            if (
                order["order_number"] not in found and order["quantity"] >= large_order_weeks() * weekly_demand
                and order["quantity"] > CAP_MULTIPLE * usual_week
            ):
                found[order["order_number"]] = {
                    "id": f"large:{order['order_number']}", "kind": "unusually_large",
                    "order_number": order["order_number"], "same_as": None, "quantity": order["quantity"],
                }
    return [found[number] for number in sorted(found)]


def _answers(
    db: Session, sku: str, candidates: list[dict[str, Any]], facts: dict[str, Any],
) -> dict[str, list[str]]:
    """The model's answers for exactly these orders, asked once and remembered."""
    key = model_answers.key("triage", sku, candidates, facts["open_orders"])
    saved = model_answers.saved(db, key)
    if saved is not None:
        return saved
    answers = {name: list(answer) for name, answer in classify(facts).items()}
    # A partial or failed answer is not kept, so it is asked again on the next run.
    if len(answers) == len(candidates):
        model_answers.save(db, key, answers)
    return answers


def check(
    db: Session, sku: str, sales: list[SalesLineView], facts: SupplyChainState, *,
    context: dict[str, Any], lessons: list[dict[str, Any]], today: date,
) -> Findings | None:
    """None when no order stands out."""
    lines = _open_lines(sales, sku, today, facts["lead_time_days"])
    orders = _orders(lines)
    usual_week = (facts.get("demand_forecast") or {}).get("usual_week", 0)
    candidates = _candidates(orders, facts["weekly_demand"], usual_week)
    if not candidates:
        return None
    flagged = {candidate["order_number"] for candidate in candidates}
    flagged |= {candidate["same_as"] for candidate in candidates if candidate["same_as"]}
    answers = _answers(db, sku, candidates, {
        "item": sku, "unit": facts.get("unit_of_measure"), "weekly_demand": facts["weekly_demand"],
        "usual_selling_week": usual_week or None,
        "lead_time_days": facts["lead_time_days"], "safety_stock": facts["safety_stock"],
        "candidates": candidates,
        "open_orders": sorted(orders, key=lambda row: row["order_number"] not in flagged)[:MAX_OTHER_ORDERS],
        "external_signals": weather_anomalies(context) + trend_anomalies(context).get(sku, []),
        "policy_lessons": lessons,
    })
    flags, excluded, one_off = [], set(), {}
    for candidate in candidates:
        number, duplicate = candidate["order_number"], candidate["kind"] == "possible_duplicate"
        if candidate["id"] in answers:
            category, reason = answers[candidate["id"]]
            source = "llm"
        else:
            category, source = "anomaly_or_duplicate" if duplicate else None, "rules"
            reason = (
                f"Same customer, quantity and date or reference as {candidate['same_as']}." if duplicate
                else f"{candidate['quantity']} against a forecast of {facts['weekly_demand']} a week."
            )
        if category == "anomaly_or_duplicate":
            excluded.add(number)
        elif category != "sustained_market_surge":
            one_off[number] = candidate["quantity"]
        flags.append({
            **{key: candidate[key] for key in ("order_number", "kind", "same_as", "quantity")},
            "category": category, "label": _LABELS[category], "reason": reason, "source": source,
        })
    adjusted: SupplyChainState = {
        **facts,
        "committed_demand": [
            {"quantity": quantity, "due_date": due.isoformat()}
            for line, quantity, due in _open_lines(sales, sku, today, 10**4) if line.order_number not in excluded
        ],
        "one_off_demand": sum(one_off.values()),
    }
    signature = model_answers.key(candidates, [flag["category"] for flag in flags])
    return Findings(signature, flags, adjusted, excluded, set(one_off))


def _quantity(proposal: SupplyChainState) -> int:
    return proposal["reorder_quantity"] if proposal.get("requires_human_approval") else 0


def combine(standard: SupplyChainState, adjusted: SupplyChainState, findings: Findings) -> SupplyChainState:
    """The proposal to save: standard figures, with the adjusted ones beside them for a person to choose."""
    if adjusted.get("status") == "needs_human_review":
        adjusted = standard
    before, after = _quantity(standard), _quantity(adjusted)
    record: dict[str, Any] = {
        "signature": findings.signature, "flags": findings.flags, "standard_quantity": before,
        "adjusted_quantity": after, "choice_required": before != after,
    }
    note = "Order check: " + "; ".join(f"{flag['order_number']} {flag['label']}" for flag in findings.flags) + "."
    if before != after:
        note += f" Counting all orders as entered: {before}. Adjusted for this: {after}."
    if before == 0 and after > 0:
        record["only_adjusted"] = True
        return {**adjusted, "summary": f"{note} {adjusted['summary']}", "demand_check": record}
    if before != after and after > 0:
        record["adjusted"] = adjusted
    return {**standard, "summary": f"{standard['summary']} {note}", "demand_check": record}
