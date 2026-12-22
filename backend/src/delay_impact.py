"""Read-only estimate of which open sales lines a late inbound shipment leaves short.

A shipment observation is joined to a verified manifest line and from there to a BC
purchase line. Company-wide stock, open receipts and unshipped sales are then replayed in
date order twice: with BC's expected receipt dates and with the carrier's later date.
Only the extra shortfall in the second run is attributed to the delay. Nothing is written.
"""

import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Annotated, Any, Literal, NamedTuple

from pydantic import BaseModel, PlainSerializer, ValidationError
from sqlalchemy.orm import Session

from agents.external_context.shipment_providers import SHIPMENT_PROVIDERS, aware_time
from src.allocation_validation import latest_snapshot, max_age
from src.integrations.business_central_reader import (
    DemandSnapshot, ItemStockView, OpenPurchaseOrders, PurchaseOrderLineView, SalesLineView,
)
from src.manifests import ManifestScope, current_manifests
from src.models import ShipmentManifest, ShipmentManifestLine

DEFAULT_BUFFER_DAYS = 3
ZERO = Decimal(0)
Quantity = Annotated[Decimal, PlainSerializer(lambda value: f"{value.normalize():f}", return_type=str)]

CAVEATS = [
    "Only purchase lines covered by a verified manifest can be flagged. Verified means the claim matches "
    "Business Central and one tracked shipment; it does not confirm the goods are on board.",
    "Stock is company-wide, so stock at another location may hide a local shortage.",
    "Open sales orders, including unreleased ones, are served in due-date order. Forecasts, safety stock, "
    "reservations, production, returns and draft purchase orders are not modelled.",
]


class LateLine(BaseModel):
    po_number: str
    po_line_no: int
    quantity: Quantity
    expected_date: date
    revised_date: date
    carrier_eta: date
    shipment_provider: str
    shipment_reference: str
    source_name: str
    manifest_id: str
    revision: int


class AffectedSale(BaseModel):
    order_number: str
    line_no: int
    due_date: date
    short_quantity: Quantity


class ItemImpact(BaseModel):
    item_number: str
    unit: str
    on_hand: Quantity
    at_risk: bool
    first_short_date: date | None
    delay_short_quantity: Quantity
    already_short_quantity: Quantity
    covered_again_on: date | None
    late_lines: list[LateLine]
    affected_sales: list[AffectedSale]
    warnings: list[str]


class SkippedLine(BaseModel):
    po_number: str
    po_line_no: int
    item_number: str
    reason: str


class DelayImpactReport(BaseModel):
    status: Literal["ok", "unavailable"]
    reason: str | None = None
    generated_at: datetime
    snapshot_fetched_at: datetime | None = None
    inbound_buffer_days: int
    items: list[ItemImpact] = []
    skipped: list[SkippedLine] = []
    caveats: list[str] = CAVEATS


class _Demand(NamedTuple):
    due: date
    order_number: str
    line_no: int
    quantity: Decimal


class _Allocation(NamedTuple):
    manifest: ShipmentManifest
    line: ShipmentManifestLine
    eta: date


def inbound_buffer_days() -> int:
    """Days from the Terminal49 port or destination date until goods can be received."""
    try:
        days = int(os.getenv("DELAY_INBOUND_BUFFER_DAYS", str(DEFAULT_BUFFER_DAYS)))
    except ValueError:
        return DEFAULT_BUFFER_DAYS
    return days if 0 <= days <= 30 else DEFAULT_BUFFER_DAYS


def shipment_etas(context: dict[str, Any]) -> dict[tuple[str, str], date]:
    """Latest current arrival or estimate per shipment; stale observations are ignored."""
    etas: dict[tuple[str, str], date] = {}
    for source in context.get("sources", []):
        if source.get("source") not in SHIPMENT_PROVIDERS:
            continue
        for item in source.get("observations", []):
            moment = aware_time(item.get("actual_at")) or aware_time(item.get("forecast_for"))
            if item.get("status") != "available" or moment is None:
                continue
            key = (item["shipment_provider"], item["shipment_reference"])
            etas[key] = max(moment.date(), etas.get(key, moment.date()))
    return etas


def _dated(value: date | None) -> date | None:
    # Business Central sends 0001-01-01 for a blank date.
    return None if value is None or value.year == 1 else value


def _unit(value: str | None) -> str:
    return (value or "").strip().upper()


def _shortfalls(on_hand: Decimal, supply: list[tuple[date, Decimal]], demand: list[_Demand]) -> list[Decimal]:
    """Unmet quantity of each demand line on its due date; demand must be in due-date order."""
    used, short = ZERO, []
    for line in demand:
        used += line.quantity
        available = on_hand + sum((qty for day, qty in supply if day <= line.due), ZERO)
        short.append(min(line.quantity, max(ZERO, used - available)))
    return short


def _covered_on(on_hand: Decimal, supply: list[tuple[date, Decimal]], needed: Decimal) -> date | None:
    running = on_hand
    for day, quantity in sorted(supply):
        running += quantity
        if running >= needed:
            return day
    return None


def _item_impact(
    item: ItemStockView, po_lines: list[tuple[str, PurchaseOrderLineView]], sales: list[SalesLineView],
    allocations: dict[str, list[_Allocation]], *, today: date, buffer_days: int,
) -> ItemImpact | None:
    baseline: list[tuple[date, Decimal]] = []
    revised: list[tuple[date, Decimal]] = []
    late: list[LateLine] = []
    warnings: set[str] = set()
    for po_number, line in po_lines:
        remaining = line.quantity - line.received_quantity
        if remaining <= 0:
            continue
        expected = _dated(line.expected_receipt_date)
        if expected is not None and expected < today:
            warnings.add("Overdue open receipts without a later carrier date are assumed to arrive today.")
        planned = None if expected is None else max(expected, today)
        arrivals = []
        for allocation in allocations.get(str(line.id), []):
            buffer = buffer_days if allocation.line.tracker_provider == "terminal49" else 0
            arrivals.append((max(allocation.eta + timedelta(days=buffer), today), allocation))
        for arrival, allocation in sorted(arrivals, key=lambda pair: pair[0], reverse=True):
            quantity = min(allocation.line.allocated_qty, remaining)
            if quantity <= 0:
                break
            remaining -= quantity
            # An early arrival is not credited; only a later one moves the revised date.
            base = planned or arrival
            baseline.append((base, quantity))
            revised.append((max(arrival, base), quantity))
            if planned is not None and arrival > planned:
                late.append(LateLine(
                    po_number=po_number, po_line_no=line.sequence, quantity=quantity,
                    expected_date=expected, revised_date=arrival, carrier_eta=allocation.eta,
                    shipment_provider=allocation.line.tracker_provider,
                    shipment_reference=allocation.line.shipment_reference,
                    source_name=allocation.manifest.source_name, manifest_id=allocation.manifest.manifest_id,
                    revision=allocation.manifest.revision,
                ))
        if remaining > 0:
            if planned is None:
                warnings.add("Open receipts without an expected date are not counted.")
            else:
                baseline.append((planned, remaining))
                revised.append((planned, remaining))
    if not late:
        return None
    demand = []
    for sale in sales:
        due = _dated(sale.shipment_date)
        if due is None:
            warnings.add("Sales lines without a shipment date are treated as due today.")
        demand.append(_Demand(
            max(due or today, today), sale.order_number, sale.sequence, sale.quantity - sale.shipped_quantity,
        ))
    demand.sort()
    everything = [line for _, line in po_lines] + sales
    if any(line.item_variant_id and line.item_variant_id.int for line in everything):
        warnings.add("Variants are netted together.")
    if len({line.location_id for line in everything if line.location_id and line.location_id.int}) > 1:
        warnings.add("Lines span several locations; check where the shortage occurs.")
    before = _shortfalls(item.inventory, baseline, demand)
    after = _shortfalls(item.inventory, revised, demand)
    affected = [
        AffectedSale(order_number=line.order_number, line_no=line.line_no, due_date=line.due,
                     short_quantity=new - old)
        for line, old, new in zip(demand, before, after) if new > old
    ]
    covered = None
    if affected:
        last = max(index for index, (old, new) in enumerate(zip(before, after)) if new > old)
        covered = _covered_on(item.inventory, revised, sum((line.quantity for line in demand[:last + 1]), ZERO))
    return ItemImpact(
        item_number=item.number, unit=item.base_unit or "", on_hand=item.inventory, at_risk=bool(affected),
        first_short_date=affected[0].due_date if affected else None,
        delay_short_quantity=sum((sale.short_quantity for sale in affected), ZERO),
        already_short_quantity=sum(before, ZERO), covered_again_on=covered,
        late_lines=late, affected_sales=affected, warnings=sorted(warnings),
    )


def delay_impacts(
    db: Session, scope: ManifestScope, context: dict[str, Any], *, now: datetime | None = None,
) -> DelayImpactReport:
    now = now or datetime.now(timezone.utc)
    buffer_days = inbound_buffer_days()

    def unavailable(reason: str, fetched: datetime | None = None) -> DelayImpactReport:
        return DelayImpactReport(
            status="unavailable", reason=reason, generated_at=now, snapshot_fetched_at=fetched,
            inbound_buffer_days=buffer_days,
        )

    saved = latest_snapshot(db, scope)
    if saved is None:
        return unavailable("No Business Central snapshot. Load open PO lines first.")
    fetched = saved.fetched_at if saved.fetched_at.tzinfo else saved.fetched_at.replace(tzinfo=timezone.utc)
    if now - fetched > max_age():
        return unavailable("The Business Central snapshot is stale. Load open PO lines again.", fetched)
    try:
        snapshot = OpenPurchaseOrders.model_validate(saved.snapshot)
    except ValidationError:
        return unavailable("The saved Business Central snapshot is invalid.", fetched)
    demand: DemandSnapshot | None = snapshot.demand
    if demand is None:
        return unavailable(snapshot.demand_error or "The snapshot has no stock or sales data. Load it again.", fetched)

    po_lines = {str(line.id): (order.number, line) for order in snapshot.orders for line in order.lines}
    etas = shipment_etas(context)
    allocations: dict[str, list[_Allocation]] = {}
    skipped: list[SkippedLine] = []

    def skip(line: ShipmentManifestLine, reason: str) -> None:
        skipped.append(SkippedLine(
            po_number=line.po_number, po_line_no=line.po_line_no, item_number=line.item_sku, reason=reason,
        ))

    for manifest, _ in current_manifests(db, scope):
        if manifest.status != "active":
            continue
        for line in manifest.lines:
            if "line_fully_received" in (line.validation_reasons or []):
                continue
            if line.status != "verified":
                skip(line, "manifest_line_not_verified")
            elif line.bc_snapshot_id != saved.id or line.bc_purchase_order_line_id not in po_lines:
                skip(line, "not_validated_against_latest_snapshot")
            elif (line.tracker_provider, line.shipment_reference) not in etas:
                skip(line, "no_current_eta")
            else:
                allocations.setdefault(line.bc_purchase_order_line_id, []).append(
                    _Allocation(manifest, line, etas[(line.tracker_provider, line.shipment_reference)])
                )

    stock = {item.number: item for item in demand.items}
    impacts = []
    for number in sorted({po_lines[line_id][1].item_number for line_id in allocations}):
        item_lines = [pair for pair in po_lines.values() if pair[1].item_number == number]
        sales = [sale for sale in demand.sales_lines if sale.item_number == number]
        item = stock.get(number)
        problem = None
        if item is None:
            problem = "item_stock_unavailable"
        elif not _unit(item.base_unit) or any(
            _unit(row.unit_of_measure) != _unit(item.base_unit)
            for row in [line for _, line in item_lines] + sales
        ):
            # The standard API has no conversion factors, so mixed units cannot be netted.
            problem = "unit_not_base_unit"
        if problem:
            for _, line in item_lines:
                for allocation in allocations.get(str(line.id), []):
                    skip(allocation.line, problem)
            continue
        impact = _item_impact(
            item, item_lines, sales, allocations, today=now.date(), buffer_days=buffer_days,
        )
        if impact:
            impacts.append(impact)
    impacts.sort(key=lambda impact: (not impact.at_risk, impact.first_short_date or date.max, impact.item_number))
    return DelayImpactReport(
        status="ok", generated_at=now, snapshot_fetched_at=fetched, inbound_buffer_days=buffer_days,
        items=impacts, skipped=skipped,
    )
