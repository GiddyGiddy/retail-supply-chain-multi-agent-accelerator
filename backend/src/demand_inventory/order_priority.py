"""Which open sales orders of an item to protect, for the exception options.

The model is asked once per set of orders; the answer is then read from the database, so the
options shown and the ones checked at decision time are the same.
"""

import os
from collections.abc import Callable
from typing import Any

from sqlalchemy.orm import Session

from agents.demand_inventory.order_priority import rank_orders
from src import model_answers
from src.integrations.business_central_reader import OpenPurchaseOrders
from src.netting import dated

MAX_ORDERS = 40


def enabled() -> bool:
    return os.getenv("ORDER_PRIORITY_ENABLED", "").strip().lower() == "true"


def open_orders(snapshot: OpenPurchaseOrders, sku: str) -> list[dict[str, Any]]:
    """The item's open sales orders, earliest first, with what is known about each."""
    demand = snapshot.demand
    orders: dict[str, dict[str, Any]] = {}
    for line in demand.sales_lines if demand else []:
        quantity = line.quantity - line.shipped_quantity
        if line.item_number != sku or quantity <= 0:
            continue
        order = orders.setdefault(line.order_number, {
            "order_number": line.order_number, "customer_number": line.customer_number,
            "customer_priority": demand.customer_priorities.get(line.customer_number or ""),
            "quantity": 0, "due": dated(line.shipment_date),
            "order_date": dated(line.order_date),
            "requested_delivery_date": dated(line.requested_delivery_date),
            "partial_shipping": line.partial_shipping,
            "external_document_number": line.external_document_number,
            "comments": [comment[:200] for comment in demand.order_comments.get(line.order_number, [])[:5]],
        })
        order["quantity"] += quantity
    ordered = sorted(orders.values(), key=lambda row: (str(row["due"] or ""), row["order_number"]))
    return [{**row, "quantity": f"{row['quantity'].normalize():f}"} for row in ordered[:MAX_ORDERS]]


def _key(sku: str, orders: list[dict[str, Any]]) -> str:
    return model_answers.key("priority", sku, orders)


def saved_priority(db: Session, snapshot: OpenPurchaseOrders, sku: str) -> dict[str, dict[str, str]]:
    """Order number to {"priority", "reason"}; empty if these orders have not been ranked."""
    if not enabled():
        return {}
    answers = model_answers.saved(db, _key(sku, open_orders(snapshot, sku))) or {}
    return {number: {"priority": priority, "reason": reason} for number, (priority, reason) in answers.items()}


def ensure_ranked(session_factory: Callable[[], Session], snapshot: OpenPurchaseOrders, sku: str) -> None:
    """Ask the model about these orders unless it has already answered. No session is held meanwhile."""
    orders = open_orders(snapshot, sku)
    if not enabled() or len(orders) < 2:
        return
    key = _key(sku, orders)
    with session_factory() as db:
        if model_answers.saved(db, key) is not None:
            return
    unit = next((item.base_unit for item in snapshot.demand.items if item.number == sku), None)
    answers = rank_orders({"item": sku, "unit": unit, "orders": orders})
    if answers:
        with session_factory() as db:
            model_answers.save(db, key, {number: list(answer) for number, answer in answers.items()})
