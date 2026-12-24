"""Time-phased projected stock, day by day, and the shape of any shortfall. Code only.

Open orders consume the forecast of their own week, so a week's demand is the larger of the two.
One-off orders are added on top. Stock reserved for open orders is not subtracted separately,
because the orders themselves are counted.
"""

from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from src.demand_inventory.forecast import weekly_demand
from src.integrations.business_central_reader import DemandSnapshot, ItemStockView
from src.netting import ZERO, Demand
from src.planning import PlanningItem

MAX_HORIZON_DAYS = 180
DEFAULT_HORIZON_DAYS = 28
_CENT = Decimal("0.01")


def _text(value: Decimal) -> str:
    return f"{value.quantize(_CENT).normalize():f}"


def project_item(
    demand: DemandSnapshot, item: ItemStockView, planned: PlanningItem | None,
    receipts: list[tuple[date, Decimal]], orders: list[Demand], *, today: date, one_off: set[str] = frozenset(),
    increase: Callable[[date], float] | None = None,
) -> dict[str, Any]:
    """Projection for one item, with the safety stock, forecast and lead time replenishment uses."""
    card = next((row for row in demand.planning_rows or [] if row.number == item.number), None)
    safety = Decimal(planned.safety_stock) if planned else card.safety_stock if card else ZERO
    weekly, _ = weekly_demand(demand, item.number, planned.weekly_demand if planned else 0, today)
    lead = max((vendor.lead_time_days for vendor in planned.vendors), default=0) if planned else 0
    return project(
        on_hand=item.inventory, safety_stock=safety, receipts=receipts,
        orders=[(line.due, line.order_number, line.quantity) for line in orders],
        weekly_forecast=Decimal(weekly), today=today, horizon_days=lead or DEFAULT_HORIZON_DAYS, one_off=one_off,
        increase=increase,
    )


def project(
    *, on_hand: Decimal, safety_stock: Decimal, receipts: list[tuple[date, Decimal]],
    orders: list[tuple[date, str, Decimal]], weekly_forecast: Decimal, today: date, horizon_days: int,
    one_off: set[str] = frozenset(), increase: Callable[[date], float] | None = None,
) -> dict[str, Any]:
    """orders are (due date, order number, open quantity); receipts and orders already due count today.

    increase gives a day's extra share of forecast demand from a scenario, such as 0.1.
    """
    latest = max((day for day, _ in receipts), default=today)
    days = min(max(horizon_days, (latest - today).days, 7), MAX_HORIZON_DAYS)
    incoming = [ZERO] * (days + 1)
    for day, quantity in receipts:
        index = max((day - today).days, 0)
        if index <= days:
            incoming[index] += quantity
    ordered, extra_ordered = [ZERO] * (days + 1), [ZERO] * (days + 1)
    for due, number, quantity in orders:
        index = max((due - today).days, 0)
        if index <= days:
            (extra_ordered if number in one_off else ordered)[index] += quantity
    unordered = [ZERO] * (days + 1)
    for start in range(0, days + 1, 7):
        week = range(start, min(start + 7, days + 1))
        days_of_demand = sum(
            (1 + Decimal(str(increase(today + timedelta(days=i)) if increase else 0)) for i in week), ZERO,
        )
        left = max(weekly_forecast * days_of_demand / 7 - sum((ordered[i] for i in week), ZERO), ZERO)
        for i in week:
            unordered[i] = left / len(week)

    projected, stock = [], on_hand
    for i in range(days + 1):
        stock += incoming[i] - ordered[i] - extra_ordered[i] - unordered[i]
        projected.append(stock.quantize(_CENT))

    def day(index: int | None) -> str | None:
        return None if index is None else (today + timedelta(days=index)).isoformat()

    first = next((i for i, value in enumerate(projected) if value < safety_stock), None)
    stockout = next((i for i, value in enumerate(projected) if value < 0), None)
    recovers, peak, trajectory = None, ZERO, "none"
    if first is not None:
        last = max(i for i, value in enumerate(projected) if value < safety_stock)
        recovers = last + 1 if last < days else None
        peak = max(safety_stock - value for value in projected[first:])
        # A dip that later supply lifts for good only needs bridging; otherwise more must be ordered.
        trajectory = "temporary_bridge_gap" if recovers is not None else "structural_deficit"
    weeks = []
    for start in range(0, days + 1, 7):
        week = range(start, min(start + 7, days + 1))
        weeks.append({
            "start": day(start),
            "receipts": _text(sum((incoming[i] for i in week), ZERO)),
            "orders": _text(sum((ordered[i] + extra_ordered[i] for i in week), ZERO)),
            "forecast": _text(sum((unordered[i] for i in week), ZERO)),
            "lowest": _text(min(projected[i] for i in week)),
            "end": _text(projected[week[-1]]),
        })
    return {
        "horizon_days": days, "weekly_forecast": _text(weekly_forecast), "safety_stock": _text(safety_stock),
        "below_safety_from": day(first), "stockout_from": day(stockout),
        "recovers_on": day(recovers),
        "bridge_quantity": _text(peak), "trajectory": trajectory, "weeks": weeks,
    }
