"""Evaluate planned items against the saved Business Central snapshot and propose orders.

Proposals still wait for human approval; nothing is written to Business Central here.
Anything that cannot be netted safely is skipped with a reason instead of being ordered.
"""

import asyncio
import logging
import math
import os
from collections.abc import Callable
from datetime import date, datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ValidationError
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from agents.demand_inventory.node import assess_inventory
from agents.graph.state import SupplyChainState
from agents.graph.workflow import run_supply_chain_workflow
from src import model_answers
from src.allocation_sourcing import supplier_risk, supply_options
from src.data_quality.allocation_validation import latest_snapshot, max_age
from src.demand_inventory import demand_scenario, demand_triage, stockout_brief
from src.demand_inventory.delay_impact import ItemImpact, delay_impacts
from src.demand_inventory.order_priority import saved_priority
from src.orchestrator.exception_options import OptionDataError, expected_receipts, order_position
from src.demand_inventory.forecast import enabled as forecast_enabled, weekly_demand
from src.integrations.business_central_reader import OpenPurchaseOrders
from src.data_quality.manifests import ManifestScope
from src.models import Approval, ReplenishmentRun
from src.open_proposals import find_open_proposal, lock_item_location, recently_rejected, rejection_signature
from src.planning import (
    PlanningError, PlanningFile, PlanningItem, from_business_central, load_planning, planning_path,
)
from src.policy_memory.lessons import relevant_lessons
from src.demand_inventory.projection import project_item

logger = logging.getLogger(__name__)

COMMAND = "Replenish planned items from the latest Business Central snapshot."
# Each run reads Business Central and saves a snapshot, so a busy company must not cause one per change.
TRIGGER_WINDOW_MINUTES = 1


class ItemResult(BaseModel):
    sku: str
    outcome: Literal["proposed", "already_open", "recently_rejected", "no_order", "skipped"]
    quantity: int | None = None
    message: str
    approval_id: str | None = None
    source: Literal["planning_file", "business_central"] = "planning_file"
    attention: bool = False


class ReplenishmentReport(BaseModel):
    status: Literal["ok", "unavailable"]
    reason: str | None = None
    generated_at: datetime
    snapshot_fetched_at: datetime | None = None
    results: list[ItemResult] = []


class _Skip(Exception):
    pass


def rejection_cooldown_days() -> int:
    try:
        days = int(os.getenv("REPLENISHMENT_REJECTION_COOLDOWN_DAYS", "7"))
    except ValueError:
        return 7
    return days if 0 <= days <= 90 else 7


def _unit(value: str | None) -> str:
    return (value or "").strip().upper()


def _facts(item: PlanningItem, snapshot: OpenPurchaseOrders, today: date) -> SupplyChainState:
    """Turn the snapshot into workflow inputs, or raise _Skip with the reason."""
    demand = snapshot.demand
    if item.sku not in demand.requested_items:
        raise _Skip("Not in the snapshot. Load open PO lines again after editing the planning file.")
    stock = next((row for row in demand.items if row.number == item.sku), None)
    if stock is None:
        raise _Skip("Business Central has no item with this number.")
    if stock.blocked:
        raise _Skip("The item is blocked in Business Central.")
    receipts = [
        line for order in snapshot.orders for line in order.lines if line.item_number == item.sku
    ] + [line for line in demand.unreleased_receipts if line.item_number == item.sku]
    sales = [line for line in demand.sales_lines if line.item_number == item.sku]
    if not _unit(stock.base_unit) or any(
        _unit(line.unit_of_measure) != _unit(stock.base_unit) for line in [*receipts, *sales]
    ):
        raise _Skip("Purchase or sales lines use a unit other than the base unit.")

    incoming = []
    for line in receipts:
        # Supply is rounded down and demand up, so fractions never hide a shortage.
        quantity = math.floor(line.quantity - line.received_quantity)
        if quantity <= 0:
            continue
        due = line.expected_receipt_date
        if due is None or due.year == 1:
            raise _Skip("An open purchase line has no expected receipt date. Set it in Business Central.")
        incoming.append({"quantity": quantity, "due_date": due.isoformat()})
    committed = []
    for line in sales:
        quantity = math.ceil(line.quantity - line.shipped_quantity)
        due = line.shipment_date
        if quantity > 0:
            committed.append({
                "quantity": quantity, "due_date": (today if due is None or due.year == 1 else due).isoformat(),
            })

    weekly, history = weekly_demand(demand, item.sku, item.weekly_demand, today)
    return {
        "deterministic": True,
        **({"demand_forecast": history} if history else {}),
        "sku": item.sku,
        "warehouse_id": item.location_code or "",
        "unit_of_measure": stock.base_unit,
        "on_hand": math.floor(stock.inventory),
        "safety_stock": item.safety_stock,
        "item_reorder_point": item.reorder_point,
        "weekly_demand": weekly,
        # The slowest vendor sets the window that existing supply has to cover.
        "lead_time_days": item.lead_time_days,
        "incoming_supply": incoming,
        "committed_demand": committed,
        "cost_currency": item.currency,
        "transfer_options": [],
        "vendor_options": [
            {**vendor.model_dump(), "approved": True, "approved_skus": [item.sku]} for vendor in item.vendors
        ],
    }


def deficit(item: PlanningItem, snapshot: OpenPurchaseOrders, today: date) -> int | None:
    """What replenishment would find missing for this item, or None if it cannot be netted."""
    try:
        facts = _facts(item, snapshot, today)
    except _Skip:
        return None
    return assess_inventory(facts)["calculated_deficit"]


def _project(
    item: PlanningItem, snapshot: OpenPurchaseOrders, impact: ItemImpact | None, today: date, *,
    excluded: set[str] = frozenset(), one_off: set[str] = frozenset(),
    increase: Callable[[date], float] | None = None,
) -> dict[str, Any] | None:
    """Day-by-day stock with incoming orders, including drafts, on their latest expected dates."""
    try:
        position = order_position(item.sku, snapshot, item, today)
    except OptionDataError:
        return None
    stock = next(row for row in snapshot.demand.items if row.number == item.sku)
    return project_item(
        snapshot.demand, stock, item, expected_receipts(position, impact, today),
        [line for line in position.demand if line.order_number not in excluded], today=today, one_off=one_off,
        increase=increase,
    )


def _open_orders(
    db: Session, item: PlanningItem, snapshot: OpenPurchaseOrders, impact: ItemImpact | None, today: date,
    excluded: set[str],
) -> supply_options.Orders | None:
    """The sales orders a supply choice is judged against, with late receipts on their later dates."""
    try:
        position = order_position(item.sku, snapshot, item, today)
    except OptionDataError:
        return None
    priority = saved_priority(db, snapshot, item.sku)
    return supply_options.Orders(
        position.on_hand, expected_receipts(position, impact, today),
        [line for line in position.demand if line.order_number not in excluded], position.sales,
        {number: entry["priority"] for number, entry in priority.items()}, item.currency, today,
    )


def _offer_signature(payload: dict[str, Any]) -> str | None:
    """Identifies the flagged orders and scenario quantities offered for a person to choose."""
    parts = [(payload.get(name) or {}).get("signature") for name in ("demand_check", "scenario")]
    return "|".join(part or "" for part in parts) if any(parts) else None


def _supersede(db: Session, existing: Approval, quantity: int, *, changed: bool = False) -> int | None:
    """Withdraw a pending replenishment proposal that is now too small or outdated. Returns its quantity."""
    previous = existing.payload.get("reorder_quantity")
    if existing.status != "pending" or not existing.payload.get("planning_snapshot_id"):
        return None
    # Half of a split order: replacing it with the whole shortage would order the other half twice.
    if existing.payload.get("split_of"):
        return None
    if quantity <= previous and not changed:
        return None
    # Conditional, so a decision made at the same moment wins.
    updated = db.execute(
        update(Approval)
        .where(Approval.id == existing.id, Approval.status == "pending")
        .values(status="superseded")
        .execution_options(synchronize_session=False)
    )
    return previous if updated.rowcount == 1 else None


def _sent_before(approval: Approval, snapshot_fetched: datetime) -> bool:
    """Whether the snapshot was read after this proposal's draft PO was created, so it already counts it."""
    dispatch = approval.dispatch
    if dispatch is None or dispatch.status != "created" or dispatch.attempt is None:
        return False
    started = dispatch.attempt.started_at
    return (started if started.tzinfo else started.replace(tzinfo=timezone.utc)) < snapshot_fetched


def _add_brief(db: Session, approval_id: str, proposal: SupplyChainState) -> None:
    """Explain a saved proposal. Done after the save, so no lock is held while the model writes."""
    trace = stockout_brief.proposal_trace(proposal)
    if trace is None:
        return
    brief = stockout_brief.cached(db, trace)
    if brief["source"] == "rules":
        text = stockout_brief.ask(trace)
        if text:
            model_answers.save(db, trace.signature, {"text": text})
            brief = trace.fill(text, "llm")
    # Conditional, so a decision made meanwhile is not overwritten.
    db.execute(
        update(Approval).where(Approval.id == approval_id, Approval.status == "pending")
        .values(payload={**proposal, "brief": brief}).execution_options(synchronize_session=False)
    )
    db.commit()


def _propose(db: Session, sku: str, proposal: SupplyChainState, snapshot_fetched: datetime) -> ItemResult:
    if proposal.get("status") == "needs_human_review":
        # Not saved: a scheduled run would otherwise add the same failure every time.
        return ItemResult(sku=sku, outcome="skipped", message=proposal["summary"])
    if not proposal["requires_human_approval"]:
        lock_item_location(db, sku, "")
        existing = find_open_proposal(db, sku)
        # A choice about orders or a scenario that have since changed must not stay open for approval.
        if (
            existing is not None and (existing.payload.get("demand_check") or existing.payload.get("scenario"))
            and _offer_signature(existing.payload) != _offer_signature(proposal)
            and _supersede(db, existing, 0, changed=True) is not None
        ):
            db.commit()
        else:
            db.rollback()
        return ItemResult(
            sku=sku, outcome="no_order", quantity=0, message=proposal["summary"],
            attention="demand_check" in proposal,
        )
    quantity = proposal["reorder_quantity"]
    lock_item_location(db, sku, "")
    existing = find_open_proposal(db, sku)
    changed = (
        existing is not None and bool(existing.payload.get("planning_source"))
        and _offer_signature(existing.payload) != _offer_signature(proposal)
    )
    replaced = None if existing is None else _supersede(db, existing, quantity, changed=changed)
    summary = proposal["summary"]
    if replaced is not None:
        why = "which no longer covers demand" if quantity > replaced else "because the orders or evidence behind it changed"
        summary = f"Replaces the pending proposal for {replaced} units, {why}. {summary}"
        proposal["replaces_approval_id"] = existing.id
    elif existing is not None:
        # The sent draft already counts as incoming, so anything still needed is not covered by it.
        previous = existing.payload.get("reorder_quantity")
        attention = True
        if _sent_before(existing, snapshot_fetched):
            message = (
                f"The draft PO for {previous} units no longer covers demand: {quantity} more are needed. "
                "No second proposal is made while it is open."
            )
        elif quantity > previous + existing.payload.get("split_first_quantity", 0):
            message = (
                f"The open proposal for {previous} units ({existing.status}) is too small: {quantity} are needed. "
                "No second proposal is made while it is open."
            )
        else:
            attention = False
            message = (
                f"A proposal for {previous} units is open ({existing.status}); today's calculation gives {quantity}."
            )
        result = ItemResult(
            sku=sku, outcome="already_open", quantity=quantity, approval_id=existing.id,
            message=message, attention=attention,
        )
        db.rollback()
        return result
    else:
        days = rejection_cooldown_days()
        if recently_rejected(db, sku, days, rejection_signature(proposal)):
            db.rollback()
            return ItemResult(
                sku=sku, outcome="recently_rejected", quantity=quantity,
                message=f"A proposal was rejected within the last {days} days.",
            )
    approval = Approval(title=proposal["title"], summary=summary, status="pending", payload=proposal)
    db.add(approval)
    db.commit()
    result = ItemResult(sku=sku, outcome="proposed", quantity=quantity, approval_id=approval.id, message=summary)
    if stockout_brief.enabled():
        _add_brief(db, approval.id, proposal)
    return result


def evaluate(
    db: Session, scope: ManifestScope, planning: PlanningFile | None, *, context: dict[str, Any],
    now: datetime | None = None,
) -> ReplenishmentReport:
    now = now or datetime.now(timezone.utc)

    def unavailable(reason: str, fetched: datetime | None = None) -> ReplenishmentReport:
        return ReplenishmentReport(status="unavailable", reason=reason, generated_at=now, snapshot_fetched_at=fetched)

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
    if snapshot.demand is None:
        return unavailable(snapshot.demand_error or "The snapshot has no stock or sales data.", fetched)

    rows = snapshot.demand.planning_rows
    if planning is None and rows is None:
        return unavailable("The snapshot has no Business Central planning data. Load open PO lines again.", fetched)

    overrides = {item.sku: item for item in planning.items} if planning else {}
    from_bc, problems = from_business_central(
        [row for row in rows or [] if row.number not in overrides], snapshot.demand, now.date(),
    )
    results = [
        ItemResult(sku=sku, outcome="skipped", message=message, source="business_central")
        for sku, message in problems.items()
    ]
    planned = [("planning_file", item) for item in overrides.values()]
    planned += [("business_central", item) for item in from_bc]
    forecasting = forecast_enabled()
    # Projections move late receipts to the carrier's dates; proposal quantities keep Business Central's.
    impacts = (
        {impact.item_number: impact for impact in delay_impacts(db, scope, context, now=now).items}
        if forecasting else {}
    )
    for source, item in planned:
        try:
            facts = _facts(item, snapshot, now.date())
        except _Skip as reason:
            results.append(ItemResult(sku=item.sku, outcome="skipped", message=str(reason), source=source))
            continue
        lessons = relevant_lessons(db, item.sku, [vendor.vendor_id for vendor in item.vendors])
        risks = supplier_risk.findings_for(
            db, item.sku, {vendor.vendor_id for vendor in item.vendors}, context or {}, now.date(),
        ) if supplier_risk.enabled() else []

        def prepared(
            inputs: SupplyChainState, excluded: set[str] = frozenset(), one_off: set[str] = frozenset(),
            increase: Callable[[date], float] | None = None,
        ) -> SupplyChainState:
            projection = _project(
                item, snapshot, impacts.get(item.sku), now.date(), excluded=excluded, one_off=one_off,
                increase=increase,
            ) if forecasting else None
            if projection and projection["stockout_from"]:
                # Known before sourcing, so vendors that arrive in time rank first.
                inputs = {**inputs, "needed_by": projection["stockout_from"], "as_of": now.date().isoformat()}
            if risks:
                inputs = {**inputs, "supplier_risk": risks}
            orders = _open_orders(db, item, snapshot, impacts.get(item.sku), now.date(), excluded)

            def sourced(sourcing_inputs: SupplyChainState) -> SupplyChainState:
                proposal = run_supply_chain_workflow(
                    COMMAND, external_context=context, inputs=sourcing_inputs, lessons=lessons,
                )
                proposal.update(planning_snapshot_id=saved.id, planning_source=source)
                if history := proposal.get("demand_forecast"):
                    proposal["summary"] += (
                        f" Demand forecast: {history['weekly']} a week from {history['weeks']} weeks of sales history."
                    )
                if projection:
                    proposal["projection"] = projection
                if orders:
                    supply_options.annotate(proposal, item, orders)
                return proposal

            proposal = sourced(inputs)
            if (proposal.get("sourcing_analysis") or {}).get("cost_guard"):
                proposal["supply_alternative"] = sourced({**inputs, "accept_premium": True})
                supply_options.add_advice(db, proposal, lessons)
            return proposal

        proposal = prepared(facts)
        findings = None
        if demand_triage.enabled() and proposal.get("status") != "needs_human_review":
            findings = demand_triage.check(
                db, item.sku, snapshot.demand.sales_lines, facts, context=context, lessons=lessons, today=now.date(),
            )
            if findings:
                adjusted = prepared(findings.adjusted_facts, findings.excluded, findings.one_off)
                proposal = demand_triage.combine(proposal, adjusted, findings)
        if demand_scenario.enabled() and proposal.get("status") != "needs_human_review":
            stock = next(row for row in snapshot.demand.items if row.number == item.sku)
            adjustments = demand_scenario.adjustments_for(
                db, item.sku, description=stock.display_name, weekly_demand=facts["weekly_demand"],
                context=context, lessons=lessons, today=now.date(),
            )
            extra = demand_scenario.extra_units(
                adjustments, facts["weekly_demand"], facts["lead_time_days"], now.date(),
            )
            if extra:
                def increase(day: date) -> float:
                    return demand_scenario.daily_increase(adjustments, day)

                variants = {"standard": prepared({**facts, "forecast_uplift": extra}, increase=increase)}
                if findings:
                    variants["adjusted"] = prepared(
                        {**findings.adjusted_facts, "forecast_uplift": extra}, findings.excluded, findings.one_off,
                        increase=increase,
                    )
                proposal = demand_scenario.combine(proposal, variants, adjustments, extra)
        results.append(_propose(db, item.sku, proposal, fetched).model_copy(update={"source": source}))
    return ReplenishmentReport(status="ok", generated_at=now, snapshot_fetched_at=fetched, results=results)


def schedule_enabled() -> bool:
    return os.getenv("REPLENISHMENT_ENABLED", "").strip().lower() == "true"


def interval_hours() -> int:
    try:
        hours = int(os.getenv("REPLENISHMENT_INTERVAL_HOURS", "6"))
    except ValueError:
        return 6
    return hours if 1 <= hours <= 24 else 6


def run_scheduled(
    session_factory: Callable[[], Session], run: Callable[[Session], ReplenishmentReport],
    *, now: datetime | None = None,
) -> None:
    now = now or datetime.now(timezone.utc)
    slot = f"{now.date().isoformat()}T{now.hour // interval_hours() * interval_hours():02d}"
    _run_in_slot(session_factory, run, slot, now)


def run_triggered(
    session_factory: Callable[[], Session], run: Callable[[Session], ReplenishmentReport],
    *, now: datetime | None = None,
) -> bool:
    """Run after a Business Central change, at most once per window. False means try again later."""
    now = now or datetime.now(timezone.utc)
    minute = now.minute // TRIGGER_WINDOW_MINUTES * TRIGGER_WINDOW_MINUTES
    return _run_in_slot(session_factory, run, f"{now.date().isoformat()}T{now.hour:02d}:{minute:02d}", now)


def run_trigger(slot: str) -> str:
    return "bc_change" if ":" in slot else "schedule"


def _run_in_slot(
    session_factory: Callable[[], Session], run: Callable[[Session], ReplenishmentReport],
    slot: str, now: datetime,
) -> bool:
    """Run once per time slot. The slot is reserved first so replicas and restarts do not repeat it."""
    with session_factory() as db:
        db.add(ReplenishmentRun(slot=slot, status="started", started_at=now))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return False
        try:
            report = run(db)
            status, saved = "complete" if report.status == "ok" else "failed", report.model_dump(mode="json")
        except Exception as error:
            logger.exception("Replenishment run failed; it will not be retried in this slot")
            db.rollback()
            reason = str(error) if isinstance(error, PlanningError) else getattr(error, "detail", "Run failed; check logs")
            status, saved = "failed", {"status": "unavailable", "reason": str(reason), "results": []}
        record = db.get(ReplenishmentRun, slot)
        record.status, record.report, record.finished_at = status, saved, datetime.now(timezone.utc)
        db.commit()
        return True


async def scheduler(run_once: Callable[[], None]) -> None:
    if not schedule_enabled():
        return
    while True:
        try:
            # Business Central reads are blocking, so keep them off the event loop.
            await asyncio.to_thread(run_once)
        except Exception:
            logger.exception("Replenishment scheduler iteration failed")
        await asyncio.sleep(600)


def planned_skus() -> set[str]:
    """Planning-file items the Business Central sync must read even without an open purchase order."""
    if not planning_path():
        return set()
    try:
        return {item.sku for item in load_planning().items}
    except PlanningError as error:
        logger.warning("Planned items are not read: %s", error)
        return set()
