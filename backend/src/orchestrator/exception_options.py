"""Cost the three ways of handling one exception from read-only data. Nothing is written.

A: buy the missing quantity from a faster vendor tier (or switch vendor after a price rise).
B: move spare stock between locations and backorder what cannot be covered.
C: do nothing and absorb it with the stock and dates already there.
The strategist model may rank these, but every figure here is computed by this module.
"""

import math
import os
from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, NamedTuple

from agents.guardrails.deterministic import requires_escalated_review
from agents.orchestrator.trade_off import tier_rank
from src.demand_inventory.delay_impact import ItemImpact
from src.integrations.business_central_reader import OpenPurchaseOrders, PurchaseOrderLineView, SalesLineView
from src.netting import ZERO, Demand, allocate, dated, shortfalls
from src.planning import PlanningItem
from src.allocation_sourcing.transfer_advice import PRIORITY_RANK, LocalShortage, advise

MAX_LINES = 40
PRICE_TOLERANCE = Decimal("0.005")


class OptionDataError(RuntimeError):
    """The saved data cannot support a safe comparison."""


class _Late(NamedTuple):
    order_number: str
    line_no: int
    due: date
    quantity: Decimal
    covered: date | None

    @property
    def days_late(self) -> int | None:
        return None if self.covered is None else max((self.covered - self.due).days, 0)


def absorb_days() -> int:
    try:
        days = int(os.getenv("EXCEPTION_ABSORB_DAYS", "3"))
    except ValueError:
        return 3
    return days if 0 <= days <= 30 else 3


def _number(value: Decimal) -> str:
    return f"{value.normalize():f}"


def _max_days(rows: list[_Late]) -> int | None:
    """0 when nothing is late, None when some of it is never covered by an open receipt."""
    days = [row.days_late for row in rows]
    return None if None in days else max(days, default=0)


def _pushed(
    on_hand: Decimal, planned: list[tuple[date, Decimal]], actual: list[tuple[date, Decimal]],
    low: Decimal, high: Decimal, due: date,
) -> Decimal:
    """Units from low to high of cumulative demand that now come after both the due date and the plan."""
    spans = []
    for day in {due, *(day for day, _ in [*planned, *actual] if day > due)}:
        had = on_hand + sum((q for arrives, q in planned if arrives <= day), ZERO)
        has = on_hand + sum((q for arrives, q in actual if arrives <= day), ZERO)
        if min(had, high) > max(has, low):
            spans.append((max(has, low), min(had, high)))
    total, reached = ZERO, low
    for start, end in sorted(spans):
        total += max(end - max(start, reached), ZERO)
        reached = max(reached, end)
    return total


def _late_rows(
    on_hand: Decimal, supply: list[tuple[date, Decimal]], demand: list[Demand], before: list[Decimal],
    planned: list[tuple[date, Decimal]] | None = None,
) -> list[_Late]:
    """Lines with units newly short on the due date; with planned, also already short units that slip further."""
    rows, running = [], ZERO
    for line, old, new in zip(demand, before, shortfalls(on_hand, supply, demand)):
        running += line.quantity
        units = (
            new - old if planned is None
            else _pushed(on_hand, planned, supply, running - line.quantity, running, line.due)
        )
        if units <= 0:
            continue
        total, covered = on_hand, None
        for day, quantity in sorted(supply):
            total += quantity
            if total >= running:
                covered = max(day, line.due)
                break
        rows.append(_Late(line.order_number, line.line_no, line.due, units, covered))
    return rows


def _rank(priority: dict[str, str], order_number: str) -> int:
    """Lower is served first; with no priority, every order ranks the same."""
    return PRIORITY_RANK.get(priority.get(order_number), 1)


def _prioritised_rows(
    on_hand: Decimal, planned: list[tuple[date, Decimal]], supply: list[tuple[date, Decimal]],
    demand: list[Demand], priority: dict[str, str], by_due_date: list[_Late],
) -> list[_Late]:
    """The same delayed units as by_due_date, moved onto the orders that can better wait."""
    def rank(line: Demand) -> int:
        return _rank(priority, line.order_number)

    was = allocate(on_hand, planned, demand, rank)
    now = allocate(on_hand, supply, demand, rank)
    rows = [
        _Late(line.order_number, line.line_no, line.due, short - old, covered)
        for line, (old, _), (short, covered) in zip(demand, was, now) if short > old
    ]
    total = sum((row.quantity for row in by_due_date), ZERO)
    return rows if sum((row.quantity for row in rows), ZERO) == total else by_due_date


def _lowest_stock(on_hand: Decimal, supply: list[tuple[date, Decimal]], demand: list[Demand]) -> Decimal:
    used, lowest = ZERO, on_hand
    for line in demand:
        used += line.quantity
        lowest = min(lowest, on_hand + sum((q for day, q in supply if day <= line.due), ZERO) - used)
    return lowest


class _Position(NamedTuple):
    unit: str
    on_hand: Decimal
    safety: Decimal
    demand: list[Demand]
    sales: list[SalesLineView]
    receipts: list[tuple[str, PurchaseOrderLineView]]


def _unit(value: str | None) -> str:
    return (value or "").strip().upper()


def _position(
    item: str, snapshot: OpenPurchaseOrders, planning: PlanningItem | None, *, today: date, drafts: bool,
) -> _Position:
    demand = snapshot.demand
    stock = next((row for row in demand.items if row.number == item), None)
    if stock is None:
        raise OptionDataError("The item is not in the snapshot. Load open PO lines again.")
    receipts = [(order.number, line) for order in snapshot.orders for line in order.lines if line.item_number == item]
    if drafts:
        receipts += [(line.order_number or "", line) for line in demand.unreleased_receipts if line.item_number == item]
    sales = [sale for sale in demand.sales_lines if sale.item_number == item]
    if not _unit(stock.base_unit) or any(
        _unit(row.unit_of_measure) != _unit(stock.base_unit) for row in [line for _, line in receipts] + sales
    ):
        raise OptionDataError("Purchase or sales lines use a unit other than the base unit.")
    card = next((row for row in demand.planning_rows or [] if row.number == item), None)
    safety = Decimal(planning.safety_stock) if planning else card.safety_stock if card else ZERO
    lines = sorted(
        Demand(max(dated(sale.shipment_date) or today, today), sale.order_number, sale.sequence,
               sale.quantity - sale.shipped_quantity)
        for sale in sales if sale.quantity > sale.shipped_quantity
    )
    return _Position(stock.base_unit, stock.inventory, safety, lines, sales, receipts)


def _open(line: PurchaseOrderLineView) -> Decimal:
    return max(line.quantity - line.received_quantity, ZERO)


def _receipts(pairs: list[tuple[str, PurchaseOrderLineView]], today: date) -> list[tuple[date, Decimal]]:
    supply = []
    for _, line in pairs:
        expected = dated(line.expected_receipt_date)
        if expected is not None and _open(line) > 0:
            supply.append((max(expected, today), _open(line)))
    return supply


def _delayed(
    pairs: list[tuple[str, PurchaseOrderLineView]], impact: ItemImpact, today: date,
) -> tuple[list[tuple[date, Decimal]], list[tuple[date, Decimal]]]:
    """Receipts as planned and with the carrier's later dates, as the delay check counts them."""
    planned, actual = [], []
    for number, line in pairs:
        remaining = _open(line)
        expected = dated(line.expected_receipt_date)
        base = None if expected is None else max(expected, today)
        for late in impact.late_lines:
            if (late.po_number, late.po_line_no) != (number, line.sequence):
                continue
            quantity = min(late.quantity, remaining)
            remaining -= quantity
            planned.append((max(late.expected_date, today), quantity))
            actual.append((late.revised_date, quantity))
        if remaining > 0 and base is not None:
            planned.append((base, remaining))
            actual.append((base, remaining))
    return planned, actual


def _confirmed(
    pairs: list[tuple[str, PurchaseOrderLineView]], trigger: dict[str, Any], today: date,
) -> tuple[list[tuple[date, Decimal]], list[tuple[date, Decimal]]]:
    """Receipts as ordered and as the supplier confirmed them; other orders are unchanged."""
    others = _receipts([pair for pair in pairs if pair[0] != trigger["po_number"]], today)
    ordered_on = date.fromisoformat(trigger["planned_date"]) if trigger.get("planned_date") else today
    confirmed_on = date.fromisoformat(trigger["confirmed_date"]) if trigger.get("confirmed_date") else ordered_on
    # What has already been received is in stock, so it is no longer on its way.
    received = sum((line.received_quantity for number, line in pairs if number == trigger["po_number"]), ZERO)
    ordered = Decimal(trigger["ordered_quantity"])
    confirmed = max(Decimal(trigger.get("confirmed_quantity") or ordered) - received, ZERO)
    ordered = max(ordered - received, ZERO)
    return (
        [*others, (max(ordered_on, today), ordered)],
        [*others, (max(confirmed_on, today), confirmed)],
    )


def _local_shortages(
    item: str, kind: str, trigger: dict[str, Any], position: _Position, snapshot: OpenPurchaseOrders, today: date,
) -> list[LocalShortage]:
    locations = snapshot.demand.locations
    if locations is None:
        return []
    codes = locations.codes
    targets = {codes.get(str(line.location_id), "") for line in position.sales if line.location_id}
    if kind == "vendor_confirmation":
        targets |= {
            codes.get(str(line.location_id), "") for number, line in position.receipts
            if number == trigger["po_number"] and line.location_id
        }

    def supply_for(pairs: list[tuple[str, PurchaseOrderLineView]]):
        if kind != "vendor_confirmation":
            supply = _receipts(pairs, today)
            return supply, supply
        if not any(number == trigger["po_number"] for number, _ in pairs):
            supply = _receipts(pairs, today)
            return supply, supply
        return _confirmed(pairs, trigger, today)

    shortages, _ = advise(
        item, locations, position.receipts, set(), position.sales, supply_for,
        safety_default=position.safety, today=today, targets=targets, all_short=kind == "demand_spike",
    )
    return shortages


def _tier_quantity(needed: Decimal, minimum: int, multiple: int) -> int:
    quantity = max(math.ceil(needed), minimum)
    return math.ceil(quantity / multiple) * multiple


def _buy_option(
    kind: str, trigger: dict[str, Any], position: _Position, planning: PlanningItem | None,
    actual: list[tuple[date, Decimal]], rows_for: Callable[[list[tuple[date, Decimal]]], list[_Late]],
    rows: list[_Late], *, short: Decimal,
    first_short: date | None, covered: date | None, company_wide: bool, delayed_quantity: Decimal,
    open_proposal: dict[str, Any] | None, today: date,
) -> dict[str, Any]:
    option: dict[str, Any] = {
        "key": "A", "title": "Split expedited buy", "feasible": False, "units_short_after": _number(short),
        "max_days_late": _max_days(rows), "added_cost": 0, "actions": [], "tiers": [],
    }
    vendors = list(planning.vendors) if planning else []
    ordered = Decimal(trigger["ordered_quantity"]) if kind == "vendor_confirmation" else ZERO
    missing = max(ordered - Decimal(trigger.get("confirmed_quantity") or ordered), ZERO) if ordered else ZERO
    confirmed_price = Decimal(trigger.get("confirmed_unit_price") or trigger.get("unit_price") or 0)
    switch = (
        kind == "vendor_confirmation" and short == 0 and missing == 0
        and "price_hike" in trigger.get("changes", [])
    )
    if switch:
        option["title"] = "Switch to another vendor"
    if kind == "vendor_confirmation":
        # The supplier who changed the terms is only used again when there is no one else.
        vendors = [v for v in vendors if v.vendor_id != trigger.get("vendor_id")] or vendors
    needed = ordered if switch else short or missing
    if not needed and kind == "demand_spike":
        needed = Decimal(trigger.get("added_demand") or 0)
    if open_proposal:
        option["explanation"] = (
            f"A proposal for {open_proposal['quantity']} {position.unit} of this item is already open "
            f"({open_proposal['status']}), so no second one is made."
        )
        return option
    if not vendors or needed <= 0:
        option["explanation"] = (
            "No vendor tier with lead time and cost is known for this item." if not vendors
            else "Nothing is missing, so there is nothing to buy."
        )
        return option

    currency = planning.currency
    for vendor in vendors:
        quantity = _tier_quantity(needed, vendor.min_order_quantity, vendor.order_multiple)
        if vendor.max_order_quantity is not None and quantity > vendor.max_order_quantity:
            continue
        arrives = today + timedelta(days=vendor.lead_time_days)
        total = round(quantity * vendor.unit_cost + vendor.delivery_cost, 2)
        if company_wide:
            supply = [*actual, (arrives, Decimal(quantity))]
            after = rows_for(supply)
            units_after = sum((row.quantity for row in after), ZERO)
            days_after = _max_days(after)
        elif first_short and arrives <= first_short:
            units_after = max(short - quantity, ZERO)
            days_after = 0 if units_after == 0 else _max_days(rows)
        else:
            units_after, days_after = short, _max_days(rows)
            if covered and first_short:
                days_after = max((min(arrives, covered) - first_short).days, 0)
        if switch:
            # The replacement must not arrive later than the order it replaces.
            helps = (
                arrives <= actual[-1][0] and currency == trigger.get("currency")
                and Decimal(str(total)) < confirmed_price * ordered
            )
            added = float(Decimal(str(total)) - Decimal(trigger["unit_price"]) * ordered)
        else:
            if short == 0:
                # Topping up or bridging; after a later date only an earlier arrival is worth anything.
                helps = "later_date" not in trigger.get("changes", []) or arrives < actual[-1][0]
            else:
                helps = units_after < short or (
                    days_after is not None and (_max_days(rows) is None or days_after < _max_days(rows))
                )
            added = total
        option["tiers"].append({
            "vendor_id": vendor.vendor_id, "quantity": quantity, "unit_cost": vendor.unit_cost,
            "delivery_cost": vendor.delivery_cost, "total": total, "currency": currency,
            "lead_time_days": vendor.lead_time_days, "on_time_rate": vendor.on_time_rate,
            "arrives": arrives.isoformat(), "in_time": first_short is None or arrives <= first_short,
            "units_short_after": _number(units_after), "max_days_late": days_after,
            "added_cost": round(added, 2), "over_limit": requires_escalated_review(total), "helps": helps,
            "shipping_mode": vendor.shipping_mode,
        })

    helpful = [tier for tier in option["tiers"] if tier["helps"]]
    if not helpful:
        option["explanation"] = (
            "No vendor can supply this quantity in one order." if not option["tiers"]
            else "No other vendor is cheaper than the new price and still in time." if switch
            else "No vendor can deliver before the open receipts already cover the shortage."
        )
        return option
    best = min(helpful, key=tier_rank)
    option.update(best, feasible=True)
    share = "" if switch or not delayed_quantity else (
        f" That is {min(round(best['quantity'] / float(delayed_quantity) * 100), 999)}% of the affected quantity."
    )
    if short == 0:
        timing = "arrives"
    else:
        timing = "arrives before the first order is due" if best["in_time"] else "arrives after the first order is due"
    action = "Replace the order with" if switch else "Top up stock with" if short == 0 else "Keep the existing order and bridge with"
    by = f" by {best['shipping_mode']}" if best["shipping_mode"] else ""
    option["explanation"] = (
        f"{action} {best['quantity']} {position.unit} from vendor {best['vendor_id']}{by} at {best['currency']} "
        f"{best['total']:.2f} including delivery; it {timing} ({best['arrives']}).{share}"
    )
    option["actions"] = [
        f"Creates a purchase proposal for {best['quantity']} {position.unit} from {best['vendor_id']}{by} "
        "in the approval queue.",
        f"Delete or cancel draft order {trigger['po_number']} in Business Central; the app does not." if switch
        else "Existing purchase orders are not changed. Ask the supplier to reduce them if that is possible.",
    ]
    return option


def _backorder(rows: list[_Late], unit: str) -> list[str]:
    return [
        f"Tell sales: {row.order_number} line {row.line_no}: {_number(row.quantity)} {unit} "
        + (f"ships about {row.days_late} day(s) late (due {row.due}, covered {row.covered})."
           if row.covered else f"has no known covering date (due {row.due}).")
        for row in rows
    ]


def _local_rows(
    shortages: list[LocalShortage], position: _Position, codes: dict[str, str], covered: date | None,
    *, with_transfers: bool, priority: dict[str, str] | None = None,
) -> list[_Late]:
    """At each short location, the orders that wait: those that can, then the latest due."""
    rows = []
    for shortage in shortages:
        late = [s for s in shortage.suggestions if s.in_time is False]
        missing = (
            shortage.uncovered_quantity + sum((s.quantity for s in late), ZERO)
            if with_transfers else shortage.short_quantity
        )
        ready = covered or (max((s.arrives for s in late if s.arrives), default=None) if with_transfers else None)
        here = [sale for sale in position.sales if codes.get(str(sale.location_id), "") == shortage.location_code]
        for sale in sorted(here, key=lambda s: (
            _rank(priority or {}, s.order_number), s.shipment_date or date.min, s.order_number,
        ), reverse=True):
            if missing <= 0:
                break
            quantity = min(missing, sale.quantity - sale.shipped_quantity)
            missing -= quantity
            due = dated(sale.shipment_date) or shortage.first_short_date
            rows.append(_Late(sale.order_number, sale.sequence, due, quantity,
                              None if ready is None else max(ready, due)))
    return rows


def _transfer_option(
    shortages: list[LocalShortage], rows: list[_Late], position: _Position, codes: dict[str, str],
    *, short: Decimal, covered: date | None, company_wide: bool, locations_known: bool,
    priority: dict[str, str],
) -> dict[str, Any]:
    transfers = [
        {"from_location": s.from_location, "to_location": shortage.location_code, "quantity": _number(s.quantity),
         "arrives": s.arrives.isoformat() if s.arrives else None, "in_time": s.in_time}
        for shortage in shortages for s in shortage.suggestions
    ]
    if company_wide:
        # Company-wide netting already counts stock at every location, so a transfer adds no units.
        late_rows, units_after = rows, short
    else:
        late_rows = _local_rows(shortages, position, codes, covered, with_transfers=True, priority=priority)
        units_after = sum((row.quantity for row in late_rows), ZERO)
    actions = [
        f"Create a transfer order in Business Central: {t['quantity']} {position.unit} from {t['from_location']} "
        f"to {t['to_location']}" + (f", arriving {t['arrives']}." if t["arrives"] else ", transit time unknown.")
        for t in transfers
    ] + _backorder(late_rows, position.unit)
    if transfers:
        explanation = (
            f"Move spare stock between locations; {_number(units_after)} {position.unit} still ship late."
        )
        if company_wide and units_after:
            explanation += " The company as a whole is short, so transfers only choose which orders wait."
    elif late_rows:
        waits = "the order(s) marked as able to wait, then the latest-due," if priority else "the latest-due"
        explanation = (
            "No other location has spare stock" if locations_known else "Location stock is not read"
        ) + f"; backorder {waits} {_number(units_after)} {position.unit} and tell sales now."
    else:
        explanation = "Nothing is short at any location, so there is nothing to move or backorder."
    return {
        "key": "B", "title": "Rebalance locations and partly backorder", "feasible": bool(transfers or late_rows),
        "units_short_after": _number(units_after), "max_days_late": _max_days(late_rows), "added_cost": 0,
        "transfers": transfers, "explanation": explanation, "actions": actions,
    }


def _absorb_option(
    kind: str, trigger: dict[str, Any], position: _Position, rows: list[_Late], *, short: Decimal,
    lowest: Decimal, max_days: int | None, already_short: Decimal,
) -> dict[str, Any]:
    extra_cost = Decimal(0)
    if kind == "vendor_confirmation" and "price_hike" in trigger.get("changes", []):
        quantity = Decimal(trigger.get("confirmed_quantity") or trigger["ordered_quantity"])
        extra_cost = (Decimal(trigger["confirmed_unit_price"]) - Decimal(trigger["unit_price"])) * quantity
    buffer = (
        f"At the worst point, orders are waiting for {_number(-lowest)} {position.unit} of stock."
        if lowest < 0 else
        f"Projected stock falls to {_number(lowest)} {position.unit} against a safety stock of "
        f"{_number(position.safety)}."
    )
    absorbable = short == 0 or (max_days is not None and max_days <= absorb_days())
    if short == 0 and already_short:
        explanation = (
            f"The change makes no order later, so expediting is not needed. {_number(already_short)} "
            f"{position.unit} were already short before it. {buffer}"
        )
    elif short == 0:
        explanation = f"Every open sales order can still ship on time, so expediting is not needed. {buffer}"
    else:
        orders = ", ".join(sorted({row.order_number for row in rows}))
        late = "with no covering receipt" if max_days is None else f"up to {max_days} day(s) late"
        explanation = (
            f"{_number(short)} {position.unit} on {orders or 'open orders'} ship {late}, even after using all stock "
            f"including safety stock. {buffer} "
            + (f"Within the {absorb_days()}-day tolerance." if absorbable else "The dates do not allow absorbing this.")
        )
    if extra_cost > 0:
        explanation += f" Accepting the new price adds {trigger['currency']} {extra_cost:.2f}."
    return {
        "key": "C", "title": "Do nothing and absorb", "feasible": True, "absorbable": absorbable,
        "units_short_after": _number(short), "max_days_late": max_days, "added_cost": float(round(extra_cost, 2)),
        "explanation": explanation, "actions": _backorder(rows, position.unit),
    }


def order_position(
    item: str, snapshot: OpenPurchaseOrders, planning: PlanningItem | None, today: date,
) -> _Position:
    """Stock, open sales and released and draft receipts of one item."""
    return _position(item, snapshot, planning, today=today, drafts=True)


def receipts_without(position: _Position, po_number: str | None, today: date) -> list[tuple[date, Decimal]]:
    """Open receipts of every other order, so one order's schedule can be replaced; None keeps all."""
    return _receipts([pair for pair in position.receipts if pair[0] != po_number], today)


def expected_receipts(position: _Position, impact: ItemImpact | None, today: date) -> list[tuple[date, Decimal]]:
    """Open receipts by the date they are now expected: the carrier's where a shipment is late."""
    return _delayed(position.receipts, impact, today)[1] if impact else receipts_without(position, None, today)


def slipping_sales(
    position: _Position, planned: list[tuple[date, Decimal]], actual: list[tuple[date, Decimal]],
) -> list[_Late]:
    """Sales lines the actual receipts leave later than the planned ones."""
    before = shortfalls(position.on_hand, planned, position.demand)
    return _late_rows(position.on_hand, actual, position.demand, before, planned)


def build(
    kind: str, item: str, trigger: dict[str, Any], *, snapshot: OpenPurchaseOrders, planning: PlanningItem | None,
    impact: ItemImpact | None, manifests: list[dict[str, Any]], open_proposal: dict[str, Any] | None, today: date,
    order_priority: dict[str, dict[str, str]] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The read-only facts for the strategist and options A, B and C."""
    if snapshot.demand is None:
        raise OptionDataError(snapshot.demand_error or "The snapshot has no stock or sales data.")
    delay = kind == "delay"
    # Priority decides who waits for a late shipment; other exceptions keep due-date order.
    order_priority = (order_priority or {}) if delay else {}
    priority = {number: entry["priority"] for number, entry in order_priority.items()}
    position = _position(item, snapshot, planning, today=today, drafts=not delay)
    codes = snapshot.demand.locations.codes if snapshot.demand.locations else {}
    if delay:
        planned, actual = _delayed(position.receipts, impact, today)
    elif kind == "vendor_confirmation":
        planned, actual = _confirmed(position.receipts, trigger, today)
    else:
        planned = actual = _receipts(position.receipts, today)
    before = (
        [ZERO] * len(position.demand) if kind == "demand_spike"
        else shortfalls(position.on_hand, planned, position.demand)
    )
    # A changed confirmation can push orders that were already late further; delays match the delay report.
    plan = planned if kind == "vendor_confirmation" else None

    def rows_for(supply: list[tuple[date, Decimal]]) -> list[_Late]:
        by_due_date = _late_rows(position.on_hand, supply, position.demand, before, plan)
        if not priority:
            return by_due_date
        return _prioritised_rows(position.on_hand, planned, supply, position.demand, priority, by_due_date)

    rows = rows_for(actual)
    short = sum((row.quantity for row in rows), ZERO)
    shortages = list(impact.local_shortages) if delay else _local_shortages(
        item, kind, trigger, position, snapshot, today,
    )
    if delay and priority and snapshot.demand.locations is not None:
        # The delay report shares spare stock by date; with priorities, protected orders get it first.
        shortages, _ = advise(
            item, snapshot.demand.locations, position.receipts,
            {(line.po_number, line.po_line_no) for line in impact.late_lines}, position.sales,
            lambda pairs: _delayed(pairs, impact, today), safety_default=position.safety, today=today,
            priority=priority,
        )
    company_wide = bool(rows) or not shortages
    first_short = rows[0].due if rows else None
    covered = None
    if company_wide and rows:
        covered = None if any(row.covered is None for row in rows) else max(row.covered for row in rows)
    elif not company_wide:
        short = sum((s.short_quantity for s in shortages), ZERO)
        first_short = min(s.first_short_date for s in shortages)
        if delay:
            covered = max(line.revised_date for line in impact.late_lines)
        elif trigger.get("confirmed_date"):
            covered = date.fromisoformat(trigger["confirmed_date"])
        rows = _local_rows(shortages, position, codes, covered, with_transfers=False, priority=priority)
    delayed_quantity = (
        sum((line.quantity for line in impact.late_lines), ZERO) if delay
        else Decimal(trigger.get("ordered_quantity") or 0)
    )
    lowest = _lowest_stock(position.on_hand, actual, position.demand)
    max_days = _max_days(rows)
    options = [
        _buy_option(
            kind, trigger, position, planning, actual, rows_for, rows, short=short,
            first_short=first_short, covered=covered, company_wide=company_wide,
            delayed_quantity=delayed_quantity, open_proposal=open_proposal, today=today,
        ),
        _transfer_option(
            shortages, rows, position, codes, short=short, covered=covered, company_wide=company_wide,
            locations_known=snapshot.demand.locations is not None, priority=priority,
        ),
        _absorb_option(
            kind, trigger, position, rows, short=short, lowest=lowest, max_days=max_days,
            already_short=sum(before, ZERO),
        ),
    ]
    facts = {
        "exception": {"kind": kind, **trigger},
        "item": item,
        "unit": position.unit,
        "today": today.isoformat(),
        "position": {
            "units_short": _number(short), "company_wide": company_wide,
            "already_short_before": _number(sum(before, ZERO)),
            "first_short_date": first_short.isoformat() if first_short else None,
            "max_days_late": max_days, "lowest_projected_stock": _number(lowest),
            "affected_sales": [
                {"order_number": r.order_number, "line_no": r.line_no, "due_date": r.due.isoformat(),
                 "short_quantity": _number(r.quantity), "covered_on": r.covered.isoformat() if r.covered else None}
                for r in rows[:MAX_LINES]
            ],
        },
        "business_central": {
            "snapshot_fetched_at": snapshot.fetched_at.isoformat(), "on_hand": _number(position.on_hand),
            "safety_stock": _number(position.safety),
            "open_sales_lines": [
                {"order_number": d.order_number, "line_no": d.line_no, "due_date": d.due.isoformat(),
                 "quantity": _number(d.quantity)} for d in position.demand[:MAX_LINES]
            ],
            "open_purchase_lines": [
                {"order_number": number, "line_no": line.sequence, "open_quantity": _number(_open(line)),
                 "expected_date": str(line.expected_receipt_date or "")}
                for number, line in position.receipts[:MAX_LINES] if _open(line) > 0
            ],
        },
        "location_advice": {
            "available": snapshot.demand.locations is not None,
            "shortages": [s.model_dump(mode="json") for s in shortages],
        },
        "verified_manifests": manifests[:MAX_LINES],
        "vendor_tiers": [v.model_dump() for v in planning.vendors] if planning else [],
        "vendor_currency": planning.currency if planning else None,
    }
    if order_priority:
        facts["order_priority"] = [
            {"order_number": number, **entry} for number, entry in sorted(order_priority.items())
            if entry["priority"] != "normal"
        ]
    if delay and impact.projection:
        facts["projection"] = {key: value for key, value in impact.projection.items() if key != "weeks"}
    return facts, options
