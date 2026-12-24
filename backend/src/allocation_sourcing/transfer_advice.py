"""Advise which location could cover a shortage that a late delivery causes somewhere else.

Advice only: nothing creates a transfer order. A source location gives up no stock it needs for
its own open sales, outgoing transfers or safety stock, and stock still on its way to it is not counted.
"""

from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, PlainSerializer

from src.integrations.business_central_reader import LocationSnapshot, PurchaseOrderLineView, SalesLineView
from src.netting import ZERO, Demand, allocate, dated, shortfalls

# Lower is served first; an order without a priority ranks as normal.
PRIORITY_RANK = {"protect": 0, "can_wait": 2}

Quantity = Annotated[Decimal, PlainSerializer(lambda value: f"{value.normalize():f}", return_type=str)]
Supply = list[tuple[date, Decimal]]
PoLines = list[tuple[str, PurchaseOrderLineView]]


class TransferSuggestion(BaseModel):
    from_location: str
    quantity: Quantity
    # None when Business Central has no shipping time for the route.
    transit_days: int | None
    arrives: date | None
    in_time: bool | None


class LocalShortage(BaseModel):
    location_code: str
    short_quantity: Quantity
    first_short_date: date
    suggestions: list[TransferSuggestion]
    uncovered_quantity: Quantity


def advise(
    item: str, locations: LocationSnapshot, po_lines: PoLines, late: set[tuple[str, int | None]],
    sales: list[SalesLineView], supply_for: Callable[[PoLines], tuple[Supply, Supply]], *,
    safety_default: Decimal, today: date, targets: set[str] | None = None, all_short: bool = False,
    priority: dict[str, str] | None = None,
) -> tuple[list[LocalShortage], list[str]]:
    """late holds (PO number, line number) of delayed lines; supply_for returns planned and delayed receipts.

    targets replaces the destinations of the late lines; all_short counts every shortfall,
    not only the part the delayed receipts add. priority maps order numbers to protect or can_wait;
    spare stock covers protected orders at every location before the others.
    """
    warnings: set[str] = set()

    def rank(line: Demand) -> int:
        return PRIORITY_RANK.get((priority or {}).get(line.order_number), 1)

    def code_of(location_id: UUID | None) -> str | None:
        if location_id is None or not location_id.int:
            return ""
        code = locations.codes.get(str(location_id))
        if code is None:
            warnings.add("A line has an unknown location and is left out of the location check.")
        return code

    def day(value: date | None) -> date:
        return max(dated(value) or today, today)

    rows = [row for row in locations.stock if row.item_number == item]
    stock: dict[str, Decimal] = {}
    for row in rows:
        if not row.in_transit:
            stock[row.location_code] = stock.get(row.location_code, ZERO) + row.quantity
    transfers = [row for row in locations.transfers if row.item_number == item]
    sold = [(code_of(sale.location_id), sale) for sale in sales]
    routes = {(route.from_location, route.to_location): route.transit_days for route in locations.routes}

    def safety(location: str) -> Decimal:
        own = [row.safety_stock for row in locations.safety
               if row.item_number == item and row.location_code == location]
        return max(own) if own else safety_default

    destinations = targets if targets is not None else {
        code_of(line.location_id) for number, line in po_lines if (number, line.sequence) in late
    }
    needs: list[tuple[date, str, Decimal]] = []
    # Short units of each location by priority rank, the ones that should be covered first.
    wanted: dict[str, list[Decimal]] = {}
    # A transfer order needs a location at both ends, so "" is neither a target nor a source.
    for target in sorted(code for code in destinations if code):
        planned, delayed = supply_for([pair for pair in po_lines if code_of(pair[1].location_id) == target])
        for transfer in transfers:
            if transfer.to_location != target:
                continue
            if dated(transfer.receipt_date) is None:
                warnings.add("Transfers without a receipt date are not counted.")
                continue
            quantity = transfer.in_transit_quantity
            if transfer.outstanding_quantity > 0 and transfer.receipt_date < today:
                # Counting goods that never left would hide the shortage.
                warnings.add("Overdue transfers that have not shipped are not counted as arriving.")
            else:
                quantity += transfer.outstanding_quantity
            if quantity > 0:
                planned.append((day(transfer.receipt_date), quantity))
                delayed.append((day(transfer.receipt_date), quantity))
        demand = [
            Demand(day(sale.shipment_date), sale.order_number, sale.sequence, sale.quantity - sale.shipped_quantity)
            for code, sale in sold if code == target
        ] + [
            Demand(day(t.shipment_date), t.document_number, 0, t.outstanding_quantity)
            for t in transfers if t.from_location == target and t.outstanding_quantity > 0
        ]
        demand.sort()
        on_hand = stock.get(target, ZERO)
        already = [ZERO] * len(demand) if all_short else shortfalls(on_hand, planned, demand)
        extra = [
            (line, after - before) for line, before, after in zip(
                demand, already, shortfalls(on_hand, delayed, demand),
            ) if after > before
        ]
        if not extra:
            continue
        short = sum((quantity for _, quantity in extra), ZERO)
        needs.append((extra[0][0].due, target, short))
        wanted[target] = [ZERO, short, ZERO]
        if priority:
            # Netted with protected orders served first, the units still unmet, most important first.
            unmet = [units for units, _ in allocate(on_hand, delayed, demand, rank)]
            left = short
            for level in (0, 1, 2):
                amount = min(left, sum((u for line, u in zip(demand, unmet) if rank(line) == level), ZERO))
                wanted[target][level], left = amount, left - amount
            wanted[target][1] += left

    if needs and stock.get("", ZERO) > 0:
        warnings.add(
            f"{stock['']:f} units have no location, so no transfer order can move them. "
            "If they are physically in a warehouse, correct that in Business Central."
        )
    # One pool of spare stock for all locations, so the same units are never offered twice.
    spare = {}
    for source, quantity in stock.items():
        if not source:
            continue
        committed = sum((s.quantity - s.shipped_quantity for code, s in sold if code == source), ZERO)
        committed += sum((t.outstanding_quantity for t in transfers if t.from_location == source), ZERO)
        spare[source] = quantity - committed - safety(source)

    needs.sort()
    suggestions: dict[str, dict[str, TransferSuggestion]] = {target: {} for _, target, _ in needs}
    # Stock that arrives in time is shared out first: protected units before the rest, and within
    # those the location running short first. Only then is late stock offered, so it never takes
    # units another location could receive in time.
    for too_late in (False, True):
        for level in (0, 1, 2):
            for first, target, _ in needs:
                sources = []
                for source, surplus in spare.items():
                    days = routes.get((source, target))
                    days = None if days is None or days < 0 else days
                    arrives = None if days is None else today + timedelta(days=days)
                    in_time = None if arrives is None else arrives <= first
                    if source == target or surplus <= 0 or (in_time is False) != too_late:
                        continue
                    order = ({True: 0, None: 1, False: 2}[in_time], days if days is not None else 0, -surplus, source)
                    sources.append((order, source, days, arrives, in_time))
                for _, source, days, arrives, in_time in sorted(sources):
                    if wanted[target][level] <= 0:
                        break
                    quantity = min(spare[source], wanted[target][level])
                    wanted[target][level] -= quantity
                    spare[source] -= quantity
                    if source in suggestions[target]:
                        suggestions[target][source].quantity += quantity
                    else:
                        suggestions[target][source] = TransferSuggestion(
                            from_location=source, quantity=quantity, transit_days=days, arrives=arrives,
                            in_time=in_time,
                        )

    shortages = [
        LocalShortage(
            location_code=target, short_quantity=short, first_short_date=first,
            suggestions=list(suggestions[target].values()), uncovered_quantity=sum(wanted[target], ZERO),
        )
        for first, target, short in sorted(needs, key=lambda need: need[1])
    ]
    return shortages, sorted(warnings)
