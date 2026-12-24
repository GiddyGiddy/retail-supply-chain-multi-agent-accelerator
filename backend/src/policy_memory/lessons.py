"""Learn operational lessons from what approvers reject or change, without touching master data.

A rejection is recorded at once. A draft order is watched in Business Central until it is
released or deleted, then compared with what was proposed. Code works out what changed and
words every lesson; the model only guesses the root cause and reads the approver's note.
Lessons are context for later runs: they change no figure and nothing in Business Central, and
an approver can retract them.
"""

import asyncio
import logging
import os
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from statistics import median
from typing import Any

from openai import OpenAIError
from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.orm import Session

from agents.graph.workflow import run_agent_job
from agents.llm import llm_configured
from agents.policy_memory.policy_critic import NoteLesson, critique
from src.integrations.business_central_reader import (
    BusinessCentralOrderNotFound, BusinessCentralReadClient, BusinessCentralReadError, PurchaseOrderDetail,
)
from src.models import (
    Approval, NegotiationCase, PolicyLesson, PolicyObservation, PurchaseOrderDispatch,
    PurchaseOrderDispatchAttempt, VendorConfirmationCheck,
)
from src.netting import dated

logger = logging.getLogger(__name__)

START_SECONDS = 45
POLL_SECONDS = 30
WATCH_EVERY = 20  # polls, so Business Central is read every ten minutes
STALE_ANALYSIS = timedelta(minutes=10)
# A draft missing longer after it was last seen may have been released and posted instead of deleted.
DELETED_IF_SEEN_WITHIN = timedelta(hours=1)
PRICE_TOLERANCE = Decimal("0.005")
MAX_EVIDENCE = 50
ReadOrder = Callable[[str], PurchaseOrderDetail]


def enabled() -> bool:
    return os.getenv("POLICY_MEMORY_ENABLED", "").strip().lower() == "true"


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _number(value: Decimal) -> str:
    return f"{value.normalize():f}"


def _decimal(value: Any) -> Decimal | None:
    try:
        return None if value is None else Decimal(str(value))
    except InvalidOperation:
        return None


def _lock(db: Session) -> None:
    if db.get_bind().dialect.name == "postgresql":
        db.execute(select(func.pg_advisory_xact_lock(func.hashtext("policy-memory"))))


def proposed_order(payload: dict[str, Any]) -> dict[str, Any] | None:
    """What a proposal asked for; None for fixed sandbox tests, which teach nothing."""
    if not payload.get("sku") or payload.get("sandbox_test"):
        return None
    source = (
        "exception_split" if payload.get("exception_case_id") else
        "delay_card" if payload.get("decision_card_id") else
        "replenishment" if payload.get("planning_snapshot_id") else "agent"
    )
    quantity, unit_cost = _decimal(payload.get("reorder_quantity")), _decimal(payload.get("unit_cost"))
    return {
        "sku": payload["sku"], "vendor_id": payload.get("selected_vendor_id"),
        "quantity": None if quantity is None else _number(quantity),
        "unit_cost": None if unit_cost is None else _number(unit_cost),
        "currency": payload.get("cost_currency"), "uom": payload.get("unit_of_measure"),
        "requested_date": (payload.get("po_draft") or {}).get("requested_delivery_date"),
        "source": source,
    }


def record_rejection(db: Session, approval: Approval, note: str | None, user: str) -> None:
    """Added to the caller's transaction, so it is saved together with the rejection."""
    proposed = proposed_order(approval.payload)
    if proposed is None:
        return
    db.add(PolicyObservation(
        approval_id=approval.id, status="queued", outcome="rejected", proposed=proposed, changes=[],
        notes=(note or "").strip() or None, decided_by=user,
    ))


def _final(order: PurchaseOrderDetail, sku: str) -> dict[str, Any]:
    lines = [line for line in order.lines if line.item_number == sku]
    dates = sorted(day for line in lines if (day := dated(line.expected_receipt_date)))
    expected = dates[0] if dates else dated(order.requested_date)
    return {
        "order_number": order.number, "status": order.status, "vendor_id": order.vendor_number or None,
        "currency": order.currency_code or os.getenv("BC_LOCAL_CURRENCY", "") or None,
        "quantity": _number(sum((line.quantity for line in lines), Decimal(0))),
        "uom": lines[0].unit_of_measure if lines else None,
        "unit_cost": _number(lines[0].unit_cost) if lines else None,
        "expected_date": expected.isoformat() if expected else None,
    }


def differences(
    proposed: dict[str, Any], baseline: dict[str, Any] | None, final: dict[str, Any],
) -> list[dict[str, Any]]:
    """What a person changed between the proposal and the released order."""
    changes = []
    if final["vendor_id"] and proposed["vendor_id"] and final["vendor_id"] != proposed["vendor_id"]:
        changes.append({"field": "vendor", "from": proposed["vendor_id"], "to": final["vendor_id"]})
    # In another unit, neither the quantity nor the price per unit can be compared.
    units = [(value or "").strip().upper() for value in (proposed["uom"], final["uom"])]
    same_unit = not all(units) or units[0] == units[1]
    quantity = _decimal(proposed["quantity"])
    if same_unit and quantity is not None and Decimal(final["quantity"]) != quantity:
        changes.append({"field": "quantity", "from": proposed["quantity"], "to": final["quantity"]})
    before, after = _decimal(proposed["unit_cost"]), _decimal(final["unit_cost"])
    if (
        same_unit and before is not None and after is not None and abs(after - before) > PRICE_TOLERANCE
        and final["currency"] in (None, proposed["currency"])
    ):
        changes.append({"field": "unit_cost", "from": proposed["unit_cost"], "to": final["unit_cost"]})
    # Business Central may set its own date on a new draft, so dates are compared with that draft.
    start, end = (baseline or {}).get("expected_date"), final["expected_date"]
    if start and end and start != end:
        days = (date.fromisoformat(end) - date.fromisoformat(start)).days
        changes.append({"field": "expected_date", "from": start, "to": end, "days": days})
    return changes


def watch_drafts(
    db: Session, read_order: ReadOrder, *, only: str | None = None, now: datetime | None = None,
) -> None:
    """Follow created drafts until they are released or deleted."""
    now = now or datetime.now(timezone.utc)
    _lock(db)
    new = select(PurchaseOrderDispatch).join(PurchaseOrderDispatchAttempt).where(
        PurchaseOrderDispatch.status == "created", PurchaseOrderDispatchAttempt.erp_order_id.is_not(None),
        ~exists().where(PolicyObservation.approval_id == PurchaseOrderDispatch.approval_id),
    )
    for dispatch in db.scalars(new):
        proposed = proposed_order(dispatch.approved_payload)
        if proposed is not None and only in (None, dispatch.approval_id):
            db.add(PolicyObservation(
                approval_id=dispatch.approval_id, status="watching", outcome="pending", proposed=proposed,
                decided_by=dispatch.approved_by,
            ))
    db.commit()
    watching = select(PolicyObservation, PurchaseOrderDispatchAttempt.erp_order_id).join(
        PurchaseOrderDispatchAttempt, PurchaseOrderDispatchAttempt.approval_id == PolicyObservation.approval_id,
    ).where(PolicyObservation.status == "watching")
    if only:
        watching = watching.where(PolicyObservation.approval_id == only)
    for observation, order_id in db.execute(watching).all():
        try:
            order = read_order(order_id)
        except BusinessCentralOrderNotFound:
            seen = observation.last_seen_at
            deleted = seen is not None and now - _aware(seen) <= DELETED_IF_SEEN_WITHIN
            observation.outcome = "deleted" if deleted else "unknown"
            observation.status, observation.changes = "queued" if deleted else "learned", []
            db.commit()
            continue
        except BusinessCentralReadError as error:
            logger.warning("Could not read a watched draft order: %s", error)
            continue
        final = _final(order, observation.proposed["sku"])
        if order.status != "Open":
            observation.baseline = observation.baseline or final
            observation.last_seen_at = now
        else:
            changes = differences(observation.proposed, observation.baseline, final)
            observation.final, observation.changes, observation.status = final, changes, "queued"
            observation.outcome = "edited" if changes else "released_unchanged"
        db.commit()


def _supplier_confirmed(db: Session, approval_id: str) -> dict[str, Any]:
    """Values from the latest supplier confirmation, to tell a supplier's limit from an approver's."""
    check = db.scalar(
        select(VendorConfirmationCheck).where(VendorConfirmationCheck.approval_id == approval_id)
        .order_by(VendorConfirmationCheck.checked_at.desc()).limit(1)
    )
    confirmed: dict[str, Any] = {}
    for finding in check.result.get("findings", []) if check else []:
        value = finding.get("confirmed")
        if finding.get("field") in ("quantity", "unit_price") and value and " per " not in value:
            confirmed[finding["field"]] = value.split()[-1]
        elif finding.get("field") in ("delivery_date", "shipping_date") and value:
            confirmed[finding["field"]] = value
    return confirmed


def _negotiated(db: Session, approval_id: str) -> NegotiationCase | None:
    """The supplier terms an approver executed; the draft then changed for the supplier's reasons."""
    return db.scalar(
        select(NegotiationCase).where(
            NegotiationCase.approval_id == approval_id, NegotiationCase.status == "executed",
        ).order_by(NegotiationCase.round.desc()).limit(1)
    )


def _supplier_entries(observation: PolicyObservation, negotiated: NegotiationCase) -> list[dict[str, Any]]:
    """What a negotiated order says about the vendor: late or partial shipments, not buyer preferences."""
    sku, vendor = observation.proposed["sku"], observation.proposed["vendor_id"]
    simulation = negotiated.simulation or {}
    scenarios = simulation.get("scenarios") or []
    if not vendor or not scenarios:
        return []
    entries = []
    planned = date.fromisoformat(simulation["planned_date"])
    latest = max(date.fromisoformat(row["arrives"]) for row in scenarios[0]["arrivals"])
    if latest > planned:
        entries.append({
            "category": "delivery_delay", "item": None, "vendor": vendor, "quarter": (planned.month - 1) // 3 + 1,
            "value": str((latest - planned).days), "quote": None,
        })
    if Decimal(simulation["unconfirmed"]) > 0:
        confirmed = Decimal(simulation["ordered"]) - Decimal(simulation["unconfirmed"])
        entries.append({
            "category": "vendor_short_supply", "item": sku, "vendor": vendor, "quarter": None,
            "value": _number(confirmed), "quote": None,
        })
    return entries


def _entries(
    observation: PolicyObservation, confirmed: dict[str, Any], note_lessons: list[NoteLesson],
) -> list[dict[str, Any]]:
    """The lessons this action supports, one per category and subject."""
    proposed = observation.proposed
    sku, vendor = proposed["sku"], proposed["vendor_id"]
    note = observation.notes[:200] if observation.notes else None
    found: dict[tuple, dict[str, Any]] = {}

    def add(category: str, *, item=None, vendor_id=None, quarter=None, value=None, quote=None) -> None:
        entry = found.setdefault((category, item, vendor_id), {
            "category": category, "item": item, "vendor": vendor_id, "quarter": quarter, "value": value,
            "quote": quote,
        })
        entry["quote"] = entry["quote"] or quote

    removed = observation.outcome == "edited" and observation.final["quantity"] == "0"
    if observation.outcome in ("rejected", "deleted") or removed:
        add("rejection", item=sku, vendor_id=vendor, quote=note)
    elif observation.outcome == "edited":
        # A new vendor brings its own dates, which say nothing about the old one.
        vendor_changed = any(change["field"] == "vendor" for change in observation.changes)
        for change in observation.changes:
            field, old, new = change["field"], change["from"], change["to"]
            if field == "quantity":
                if _decimal(confirmed.get("quantity")) == Decimal(new):
                    add("vendor_short_supply", item=sku, vendor_id=vendor, value=new)
                else:
                    category = "quantity_cap" if Decimal(new) < Decimal(old) else "quantity_increase"
                    add(category, item=sku, value=new)
            elif field == "vendor":
                add("vendor_change", item=sku, vendor_id=old, value=new)
            elif field == "unit_cost":
                add("price_change", item=sku, vendor_id=vendor, value=new)
            elif field == "expected_date" and change["days"] > 0 and vendor and not vendor_changed:
                quarter = (date.fromisoformat(old).month - 1) // 3 + 1
                add("delivery_delay", vendor_id=vendor, quarter=quarter, value=str(change["days"]))
    for lesson in note_lessons:
        if lesson.category == "quantity_cap":
            add("quantity_cap", item=sku, value=lesson.value, quote=lesson.quote)
        elif lesson.category == "delivery_delay" and vendor:
            add("delivery_delay", vendor_id=vendor, quarter=lesson.quarter, value=lesson.value, quote=lesson.quote)
        elif lesson.category == "vendor_change" and vendor and lesson.value != vendor:
            add("vendor_change", item=sku, vendor_id=vendor, value=lesson.value, quote=lesson.quote)
    return list(found.values())


def statement(lesson: PolicyLesson) -> str:
    """Worded by code from the evidence, so it can say no more than the approver did."""
    evidence = lesson.evidence
    values = [row["value"] for row in evidence if row.get("value") is not None]
    latest = values[-1] if values else None
    unit = evidence[-1].get("uom") or "units"
    split = "split-buy " if all(row["source"] == "exception_split" for row in evidence) else ""
    item, vendor = lesson.item_number, lesson.vendor_id
    if lesson.category == "quantity_cap":
        text = f"Approver capped {split}orders of {item} at {latest} {unit}"
    elif lesson.category == "quantity_increase":
        text = f"Approver raised {split}orders of {item} to {latest} {unit}"
    elif lesson.category == "vendor_change":
        text = f"Approver switched {item} from vendor {vendor} to vendor {latest}"
    elif lesson.category == "delivery_delay":
        quarter = f" in Q{lesson.quarter}" if lesson.quarter else ""
        text = f"Vendor {vendor} delivery dates{quarter} were moved about {median(map(int, values)):g} day(s) later"
    elif lesson.category == "price_change":
        text = f"The unit price of {item} from vendor {vendor} was changed to {latest} before release"
    elif lesson.category == "vendor_short_supply":
        text = f"Vendor {vendor} confirmed less {item} than ordered and the order was cut to {latest} {unit}"
    else:
        source = f" from vendor {vendor}" if vendor else ""
        text = f"Approver rejected or removed {split}proposals for {item}{source}"
    count = len(evidence)
    against = f", {lesson.contrary} against" if lesson.contrary else ""
    text += f" ({count} time{'' if count == 1 else 's'}{against})."
    quote = next((row["quote"] for row in reversed(evidence) if row.get("quote")), None)
    return f'{text} Approver note: "{quote}"' if quote else text


def _apply(
    db: Session, observation: PolicyObservation, confirmed: dict[str, Any], note_lessons: list[NoteLesson],
    now: datetime,
) -> None:
    proposed = observation.proposed
    released = observation.outcome in ("edited", "released_unchanged")
    negotiated = _negotiated(db, observation.approval_id) if released else None
    entries = (
        _supplier_entries(observation, negotiated) if negotiated else
        _entries(observation, confirmed, note_lessons)
    )
    for entry in entries:
        quarter = entry["quarter"]
        key = "|".join(str(part or "") for part in (entry["category"], entry["item"], entry["vendor"], quarter))
        lesson = db.scalar(select(PolicyLesson).where(PolicyLesson.key == key))
        if lesson is None:
            lesson = PolicyLesson(
                key=key, category=entry["category"], item_number=entry["item"], vendor_id=entry["vendor"],
                quarter=quarter, evidence=[], contrary=0, status="active",
            )
            db.add(lesson)
        lesson.evidence = [*lesson.evidence, {
            "observation_id": observation.id, "value": entry["value"], "quote": entry["quote"],
            "source": proposed["source"], "uom": proposed["uom"], "on": now.date().isoformat(),
        }][-MAX_EVIDENCE:]
        lesson.statement, lesson.updated_at = statement(lesson), now
    if observation.outcome != "released_unchanged" or negotiated:
        return
    # An order released unchanged argues against lessons that would have changed it.
    quantity = _decimal(proposed["quantity"])
    for lesson in db.scalars(select(PolicyLesson).where(PolicyLesson.item_number == proposed["sku"])):
        latest = next((row["value"] for row in reversed(lesson.evidence) if row.get("value")), None)
        broken = (
            (lesson.category == "quantity_cap" and quantity is not None and quantity > Decimal(latest))
            or (lesson.category == "quantity_increase" and quantity is not None and quantity < Decimal(latest))
            or (lesson.category == "vendor_change" and lesson.vendor_id == proposed["vendor_id"])
        )
        if broken:
            lesson.contrary += 1
            lesson.statement, lesson.updated_at = statement(lesson), now


def _learn(session_factory: Callable[[], Session], observation_id: str, now: datetime) -> int:
    with session_factory() as db:
        claimed = db.execute(
            update(PolicyObservation)
            .where(PolicyObservation.id == observation_id, PolicyObservation.status == "queued")
            .values(status="analyzing", claimed_at=now).execution_options(synchronize_session=False)
        )
        db.commit()
        if claimed.rowcount != 1:
            return 0
        observation = db.get(PolicyObservation, observation_id)
        confirmed = _supplier_confirmed(db, observation.approval_id)
        note = observation.notes or ""
        case = {
            "proposed": observation.proposed, "action": observation.outcome, "final": observation.final,
            "changes": observation.changes, "supplier_confirmed": confirmed or None,
        }
    root_cause, note_lessons = "", []
    # The session is closed while the model thinks. An unchanged release has nothing to explain.
    if case["action"] != "released_unchanged" and llm_configured():
        try:
            root_cause, note_lessons = critique(case, note)
        except (OpenAIError, ValueError) as error:
            logger.warning("Policy critique failed; lessons come from the changes alone: %s", type(error).__name__)
    with session_factory() as db:
        _lock(db)
        observation = db.get(PolicyObservation, observation_id)
        if observation.status != "analyzing":
            return 0
        _apply(db, observation, confirmed, note_lessons, now)
        observation.root_cause, observation.status = root_cause or None, "learned"
        db.commit()
    return 1


def analyze_queued(session_factory: Callable[[], Session], *, now: datetime | None = None) -> int:
    """Turn recorded actions into lessons. Returns how many actions were processed."""
    now = now or datetime.now(timezone.utc)
    with session_factory() as db:
        db.execute(
            update(PolicyObservation).where(
                PolicyObservation.status == "analyzing", PolicyObservation.claimed_at < now - STALE_ANALYSIS,
            ).values(status="queued").execution_options(synchronize_session=False)
        )
        db.commit()
        queued = list(db.scalars(
            select(PolicyObservation.id).where(PolicyObservation.status == "queued")
            .order_by(PolicyObservation.created_at)
        ))
    learned = 0
    for observation_id in queued:
        try:
            learned += _learn(session_factory, observation_id, now)
        except Exception:
            logger.exception("Could not learn from observation %s", observation_id)
    return learned


def relevant_lessons(db: Session, sku: str, vendor_ids: list[str | None], limit: int = 8) -> list[dict[str, Any]]:
    """Active lessons about the item or one of its vendors that the evidence still supports."""
    if not enabled():
        return []
    vendors = [vendor for vendor in vendor_ids if vendor]
    rows = db.scalars(select(PolicyLesson).where(
        PolicyLesson.status == "active",
        or_(PolicyLesson.item_number == sku, and_(PolicyLesson.item_number.is_(None), PolicyLesson.vendor_id.in_(vendors))),
    ).order_by(PolicyLesson.updated_at.desc()))
    supported = [row for row in rows if row.contrary <= len(row.evidence)]
    supported.sort(key=lambda row: len(row.evidence), reverse=True)
    return [
        {
            "id": row.id, "category": row.category, "item_number": row.item_number, "vendor_id": row.vendor_id,
            "statement": row.statement, "supporting": len(row.evidence), "contrary": row.contrary,
        }
        for row in supported[:limit]
    ]


def memory(db: Session) -> dict[str, list]:
    return {
        "lessons": list(db.scalars(select(PolicyLesson).order_by(PolicyLesson.updated_at.desc()).limit(200))),
        "observations": list(db.scalars(
            select(PolicyObservation).order_by(PolicyObservation.created_at.desc()).limit(20)
        )),
    }


async def policy_loop(
    session_factory: Callable[[], Session],
    open_reader: Callable[[], AbstractContextManager[BusinessCentralReadClient]],
) -> None:
    if not enabled():
        return

    def watch() -> None:
        with open_reader() as client, session_factory() as db:
            watch_drafts(db, client.read_purchase_order)

    await asyncio.sleep(START_SECONDS)
    poll = 0
    while True:
        steps: list[Callable[[], Any]] = [lambda: analyze_queued(session_factory)]
        if poll % WATCH_EVERY == 0:
            steps.insert(0, watch)
        for step in steps:
            try:
                await asyncio.to_thread(run_agent_job, "policy_memory", step)
            except Exception as error:
                logger.warning("Policy memory step failed: %s", error)
        poll += 1
        await asyncio.sleep(POLL_SECONDS)
