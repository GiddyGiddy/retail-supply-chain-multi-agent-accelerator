"""Decision cards: wait, transfer, buy or expedite for each shortage a delay causes.

A card expires with the tracking data behind it and is withdrawn when the data shows the
shortage is gone. Missing or stale data is never read as recovery. Only "buy" creates
anything: a proposal that still needs approval like any other.
"""

import asyncio
import hashlib
import json
import logging
import math
from collections.abc import Callable
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from agents.graph.workflow import run_agent_job
from agents.guardrails.deterministic import requires_escalated_review
from agents.procurement_vendor.node import build_po_draft
from src import model_answers
from src.data_quality.allocation_validation import latest_snapshot
from src.demand_inventory import stockout_brief
from src.demand_inventory.delay_impact import ItemImpact, delay_impacts, shipment_expiries
from src.external_context.collection import get_latest
from src.integrations.business_central_reader import OpenPurchaseOrders
from src.data_quality.manifests import ManifestScope, manifest_scope_from_env
from src.models import Approval, DecisionCard
from src.open_proposals import find_open_proposal, lock_item_location
from src.planning import PlanningItem, merged_items
from src.policy_memory.lessons import relevant_lessons

logger = logging.getLogger(__name__)

START_SECONDS = 60
INTERVAL_SECONDS = 600


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _number(value: Decimal) -> str:
    return f"{value.normalize():f}"


def planning_items(db: Session, scope: ManifestScope) -> tuple[dict[str, PlanningItem], str]:
    """Vendor data with the same precedence as replenishment: planning file, then item card."""
    saved = latest_snapshot(db, scope)
    snapshot = OpenPurchaseOrders.model_validate(saved.snapshot) if saved else None
    return merged_items(snapshot.demand if snapshot else None), saved.id if saved else ""


def _buy(item: PlanningItem | None, short: Decimal, first_short: date, covered: date | None, today: date) -> dict:
    if item is None:
        return {"available": False, "reason": "No vendor, lead time or cost for this item."}

    def order(option) -> tuple[int, float]:
        quantity = max(math.ceil(short), option.min_order_quantity)
        quantity = math.ceil(quantity / option.order_multiple) * option.order_multiple
        return quantity, round(quantity * option.unit_cost + option.delivery_cost, 2)

    able = [
        option for option in item.vendors
        if option.max_order_quantity is None or order(option)[0] <= option.max_order_quantity
    ]
    if not able:
        return {"available": False, "reason": "No vendor can supply this quantity in one order."}
    vendor = min(able, key=lambda option: (option.lead_time_days, order(option)[1]))
    quantity, total = order(vendor)
    arrives = today + timedelta(days=vendor.lead_time_days)
    return {
        "available": True, "vendor_id": vendor.vendor_id, "quantity": quantity, "unit_cost": vendor.unit_cost,
        "delivery_cost": vendor.delivery_cost, "shipping_mode": vendor.shipping_mode,
        "currency": item.currency, "total": total, "lead_time_days": vendor.lead_time_days,
        "arrives": arrives.isoformat(), "in_time": arrives <= first_short,
        # A new order that lands after the late one changes nothing.
        "helps": covered is None or arrives < covered,
        "over_limit": requires_escalated_review(total),
    }


def build_content(impact: ItemImpact, item: PlanningItem | None, today: date) -> dict[str, Any]:
    local = impact.local_shortages
    short = impact.delay_short_quantity if impact.at_risk else sum(
        (shortage.short_quantity for shortage in local), Decimal(0)
    )
    first = min(
        day for day in [impact.first_short_date, *(shortage.first_short_date for shortage in local)] if day
    )
    covered = impact.covered_again_on if impact.at_risk else None
    if not impact.at_risk:
        covered = max(line.revised_date for line in impact.late_lines)
    return {
        "unit": impact.unit, "short_quantity": _number(short), "first_short_date": first.isoformat(),
        # False means the company has enough stock and only one or more locations are short.
        "company_wide": impact.at_risk,
        "affected_orders": sorted({sale.order_number for sale in impact.affected_sales}),
        "wait": {
            "covered_on": covered.isoformat() if covered else None,
            "days_short": (covered - first).days if covered else None,
        },
        "transfers": [
            {"to_location": shortage.location_code, **suggestion.model_dump(mode="json")}
            for shortage in local for suggestion in shortage.suggestions
        ],
        "buy": _buy(item, short, first, covered, today),
        "late_lines": [
            {"po_number": line.po_number, "po_line_no": line.po_line_no, "expected": line.expected_date.isoformat(),
             "revised": line.revised_date.isoformat(), "shipment": line.shipment_reference}
            for line in impact.late_lines
        ],
    }


def _version(content: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


def delay_expiry(impact: ItemImpact, context: dict[str, Any], first_short: str, now: datetime) -> datetime:
    """The earliest moment at which some of the card's facts stop being true."""
    expiries = shipment_expiries(context)
    moments = [
        expiries[line.shipment_provider, line.shipment_reference]
        for line in impact.late_lines if (line.shipment_provider, line.shipment_reference) in expiries
    ]
    day = date.fromisoformat(first_short)
    moments.append(datetime.combine(max(day, now.date()), time.max, timezone.utc))
    return min(moments)


def shortage_worse(content: dict[str, Any], decided: dict[str, Any]) -> bool:
    return (
        Decimal(content["short_quantity"]) > Decimal(decided["short_quantity"])
        or content["first_short_date"] < decided["first_short_date"]
    )


def refresh(db: Session, scope: ManifestScope, context: dict[str, Any], *, now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc)
    # One refresh at a time, or two replicas would each create a card.
    if db.get_bind().dialect.name == "postgresql":
        db.execute(select(func.pg_advisory_xact_lock(func.hashtext("decision-cards"))))
    live = db.scalars(
        select(DecisionCard).where(DecisionCard.status.in_(("open", "decided"))).order_by(DecisionCard.created_at)
    ).all()
    for card in live:
        if card.status == "open" and _aware(card.expires_at) <= now:
            card.status = "expired"
    report = delay_impacts(db, scope, context, now=now)
    if report.status != "ok":
        db.commit()
        return
    unknown = {line.item_number for line in report.skipped}
    shortages = {impact.item_number: impact for impact in report.items if impact.at_risk or impact.local_shortages}
    for card in live:
        if card.item_number not in shortages and card.item_number not in unknown:
            if card.status == "open":
                card.status = "withdrawn"
            elif card.status == "decided":
                card.status = "closed"

    def explained(number: str, content: dict[str, Any], impact: ItemImpact) -> dict[str, Any]:
        # The projection and brief are not the card's figures, so they do not change the version.
        if impact.projection:
            content = {**content, "projection": impact.projection}
        if not stockout_brief.enabled():
            return content
        return {**content, "brief": stockout_brief.cached(db, stockout_brief.card_trace(number, content))}

    planning, _ = planning_items(db, scope)
    for number, impact in shortages.items():
        content = build_content(impact, planning.get(number), now.date())
        expires = delay_expiry(impact, context, content["first_short_date"], now)
        current = next((card for card in live if card.item_number == number and card.status == "open"), None)
        if current is not None:
            current.version, current.content, current.expires_at = (
                _version(content), explained(number, content, impact), expires,
            )
            continue
        decided = [card for card in live if card.item_number == number and card.status == "decided"]
        if decided and not shortage_worse(content, decided[-1].content):
            continue
        if expires > now:
            db.add(DecisionCard(
                item_number=number, content=explained(number, content, impact), version=_version(content),
                expires_at=expires,
            ))
    db.commit()


def write_briefs(session_factory: Callable[[], Session]) -> None:
    """Have the model phrase the briefs of open cards. Not done while a page waits or a lock is held."""
    with session_factory() as db:
        pending = [
            (card.id, card.version, card.item_number, card.content)
            for card in db.scalars(select(DecisionCard).where(DecisionCard.status == "open"))
            if (card.content.get("brief") or {}).get("source") == "rules"
        ]
    for card_id, version, item, content in pending:
        trace = stockout_brief.card_trace(item, content)
        text = stockout_brief.ask(trace)
        if not text:
            continue
        with session_factory() as db:
            model_answers.save(db, trace.signature, {"text": text})
            db.execute(
                update(DecisionCard)
                .where(DecisionCard.id == card_id, DecisionCard.status == "open", DecisionCard.version == version)
                .values(content={**content, "brief": trace.fill(text, "llm")})
                .execution_options(synchronize_session=False)
            )
            db.commit()


def purchase_proposal(
    sku: str, unit: str, buy: dict[str, Any], *, title: str, reason: str, snapshot_id: str,
    extra: dict[str, Any],
) -> Approval:
    """A pending vendor proposal for figures a person chose; it still needs approval."""
    if mode := buy.get("shipping_mode"):
        reason += f" Ship by {mode}: tell the vendor, the order does not carry it."
    state = {
        "sku": sku, "reorder_quantity": buy["quantity"], "unit_cost": buy["unit_cost"],
        "selected_vendor_id": buy["vendor_id"], "warehouse_id": None, "cost_currency": buy["currency"],
        "unit_of_measure": unit, "sourcing_analysis": {"selected": {"lead_time_days": buy["lead_time_days"]}},
    }
    po = build_po_draft(state)
    summary = f"Buy {buy['quantity']} {unit} from {buy['vendor_id']} ({buy['currency']} {po.total_amount:.2f}), {reason}"
    return Approval(title=title, summary=summary, status="pending", payload={
        **state, "warehouse_id": "", "sourcing_strategy": "VENDOR_PO", "po_draft": po.model_dump(mode="json"),
        "total_estimated_cost": po.total_amount, "escalated_review": buy["over_limit"],
        "po_lifecycle_status": "PENDING_APPROVAL", "requires_human_approval": True, "title": title,
        "summary": summary, "planning_snapshot_id": snapshot_id, **extra,
    })


def _proposal(card: DecisionCard, snapshot_id: str, lessons: list[dict[str, Any]]) -> Approval:
    buy = card.content["buy"]
    freight = buy.get("delivery_cost")
    return purchase_proposal(
        card.item_number, card.content["unit"], buy, title=f"Delay cover: {card.item_number}",
        reason=(
            f"chosen on a delay decision card: short {card.content['short_quantity']} "
            f"from {card.content['first_short_date']}. The delayed order still arrives."
            + (f" Delivery cost {buy['currency']} {freight:.2f} is not in the order total." if freight else "")
        ),
        snapshot_id=snapshot_id, extra={
            "decision_card_id": card.id, "policy_lessons": lessons,
            **({"brief": card.content["brief"]} if card.content.get("brief") else {}),
        },
    )


def decide(
    db: Session, card_id: str, choice: str, version: str, user: str, *, scope: ManifestScope,
    context: dict[str, Any], expedite_cost: Decimal | None = None, expedite_arrival: date | None = None,
    now: datetime | None = None,
) -> DecisionCard:
    now = now or datetime.now(timezone.utc)
    # The choice is checked against current data, not against what was true when the page loaded.
    refresh(db, scope, context, now=now)
    card = db.get(DecisionCard, card_id)
    if card is None:
        raise HTTPException(status_code=404, detail="Decision card not found")
    if card.status != "open":
        raise HTTPException(status_code=409, detail=f"This card is {card.status}")
    if card.version != version:
        raise HTTPException(status_code=409, detail="The figures changed. Review the card again.")

    decision = None
    if choice == "transfer" and not card.content["transfers"]:
        raise HTTPException(status_code=422, detail="No transfer is available on this card")
    if choice == "expedite":
        if expedite_cost is None or expedite_arrival is None or expedite_arrival < now.date():
            raise HTTPException(status_code=422, detail="Give the expedite cost and a future arrival date")
        decision = {"cost": _number(expedite_cost), "arrival": expedite_arrival.isoformat()}
    if choice == "buy" and not card.content["buy"]["available"]:
        raise HTTPException(status_code=422, detail="Buying is not available on this card")

    claimed = db.execute(
        update(DecisionCard)
        .where(DecisionCard.id == card_id, DecisionCard.status == "open", DecisionCard.version == version)
        .values(status="decided", choice=choice, decision=decision, decided_by=user, decided_at=now)
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        db.rollback()
        raise HTTPException(status_code=409, detail="The card was already decided")
    if choice == "buy":
        lock_item_location(db, card.item_number, "")
        if find_open_proposal(db, card.item_number) is not None:
            db.rollback()
            raise HTTPException(
                status_code=409, detail="A proposal for this item is already open. See the approval queue.",
            )
        lessons = relevant_lessons(db, card.item_number, [card.content["buy"].get("vendor_id")])
        approval = _proposal(card, planning_items(db, scope)[1], lessons)
        db.add(approval)
        db.flush()
        db.execute(update(DecisionCard).where(DecisionCard.id == card_id).values(approval_id=approval.id))
    db.commit()
    db.refresh(card)
    return card


def list_cards(db: Session) -> list[DecisionCard]:
    """Open cards, then the latest twenty others."""
    cards = db.scalars(select(DecisionCard).order_by(DecisionCard.created_at.desc()).limit(200)).all()
    return [card for card in cards if card.status == "open"] + [card for card in cards if card.status != "open"][:20]


async def decision_card_loop(session_factory: Callable[[], Session]) -> None:
    def once() -> None:
        with session_factory() as db:
            refresh(db, manifest_scope_from_env(), get_latest(db))
        if stockout_brief.enabled():
            write_briefs(session_factory)

    await asyncio.sleep(START_SECONDS)
    while True:
        try:
            await asyncio.to_thread(run_agent_job, "orchestrator", once)
        except Exception as error:
            # Without a configured manifest scope there is nothing to refresh.
            logger.warning("Decision cards were not refreshed: %s", error)
        await asyncio.sleep(INTERVAL_SECONDS)
