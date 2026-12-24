"""Raise complex exceptions from live Business Central data and get them ranked for a person.

Three triggers queue a case: an inbound delay that causes a shortage, a supplier confirmation with
less quantity, a higher price or a later date, and a Business Central change that brings a demand
spike while the weather or search interest is unusual. A background loop costs the options and asks
the strategist to rank them. Only choosing option A creates anything: a proposal awaiting approval.
"""

import asyncio
import hashlib
import json
import logging
import os
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from agents.graph.workflow import run_agent_job
from agents.orchestrator.trade_off import trade_off_graph
from src.data_quality.allocation_validation import latest_snapshot, max_age
from src.orchestrator.decision_cards import build_content, delay_expiry, planning_items, purchase_proposal, shortage_worse
from src.demand_inventory.delay_impact import DelayImpactReport, ItemImpact, delay_impacts
from src.orchestrator.exception_options import OptionDataError, build
from src.external_context.collection import get_latest
from src.integrations.business_central_reader import OpenPurchaseOrders
from src.data_quality.manifests import ManifestScope, current_manifests, manifest_scope_from_env
from src.models import BusinessCentralOrderSnapshot, ExceptionCase
from src.open_proposals import find_open_proposal, lock_item_location
from src.demand_inventory.order_priority import enabled as order_priority_enabled, ensure_ranked, saved_priority
from src.policy_memory.lessons import relevant_lessons

logger = logging.getLogger(__name__)

START_SECONDS = 30
POLL_SECONDS = 30
DELAY_CHECK_EVERY = 20  # polls, so every ten minutes
STALE_ANALYSIS = timedelta(minutes=10)
VENDOR_CASE_DAYS = timedelta(days=7)
DEMAND_CASE_HOURS = timedelta(hours=24)
LIVE = ("queued", "analyzing", "open")
SEVERE_CONDITIONS = {"Thunderstorm", "Snow", "Squall", "Tornado", "Ash"}
HOT_C, COLD_C = 35, -10
Refresh = Callable[[Session, set[str]], Any]


def enabled() -> bool:
    return os.getenv("EXCEPTION_STRATEGY_ENABLED", "").strip().lower() == "true"


def spike_percent() -> int:
    try:
        percent = int(os.getenv("EXCEPTION_DEMAND_SPIKE_PERCENT", "50"))
    except ValueError:
        return 50
    return percent if 1 <= percent <= 1000 else 50


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _lock(db: Session) -> None:
    if db.get_bind().dialect.name == "postgresql":
        db.execute(select(func.pg_advisory_xact_lock(func.hashtext("exception-cases"))))


def _upsert(
    db: Session, *, kind: str, key: str, item: str, trigger: dict[str, Any], material: Any,
    expires: datetime, now: datetime, reopen: Callable[[ExceptionCase], bool] | None = None,
) -> None:
    signature = _hash(material)
    latest = db.scalar(
        select(ExceptionCase).where(ExceptionCase.key == key).order_by(ExceptionCase.created_at.desc()).limit(1)
    )
    if latest is not None and latest.status in LIVE:
        latest.expires_at = expires
        if latest.signature != signature:
            latest.trigger, latest.signature, latest.status, latest.error = trigger, signature, "queued", None
        return
    if latest is not None and latest.status == "decided":
        if latest.signature == signature or (reopen is not None and not reopen(latest)):
            return
    if expires > now:
        db.add(ExceptionCase(
            key=key, kind=kind, item_number=item, trigger=trigger, signature=signature, expires_at=expires,
            created_at=now,
        ))


def _withdraw(db: Session, *conditions: Any) -> None:
    db.execute(
        update(ExceptionCase).where(ExceptionCase.status.in_(LIVE), *conditions).values(status="withdrawn")
        .execution_options(synchronize_session="fetch")
    )


def detect_delays(
    db: Session, scope: ManifestScope, context: dict[str, Any], *,
    report: DelayImpactReport | None = None, now: datetime | None = None,
) -> None:
    now = now or datetime.now(timezone.utc)
    report = report or delay_impacts(db, scope, context, now=now)
    if report.status != "ok":
        return
    _lock(db)
    shortages = {impact.item_number: impact for impact in report.items if impact.at_risk or impact.local_shortages}
    # An item whose shipment could not be assessed may still be short, so its case stays.
    unknown = {line.item_number for line in report.skipped}
    _withdraw(db, ExceptionCase.kind == "delay", ExceptionCase.item_number.not_in(set(shortages) | unknown))
    for number, impact in shortages.items():
        content = build_content(impact, None, now.date())
        trigger = {
            key: content[key]
            for key in ("short_quantity", "first_short_date", "company_wide", "affected_orders", "late_lines")
        }
        _upsert(
            db, kind="delay", key=f"delay:{number}", item=number, trigger=trigger, material=trigger,
            expires=delay_expiry(impact, context, content["first_short_date"], now), now=now,
            reopen=lambda case, content=content: shortage_worse(content, case.trigger),
        )
    db.commit()


def record_confirmation(
    db: Session, approval_id: str, sku: str, vendor_id: str | None, changes: dict[str, Any] | None, *,
    now: datetime | None = None,
) -> None:
    """changes is None when the latest check shows nothing that needs a trade-off."""
    now = now or datetime.now(timezone.utc)
    _lock(db)
    key = f"vendor_confirmation:{approval_id}"
    if changes is None:
        _withdraw(db, ExceptionCase.key == key)
    else:
        trigger = {**changes, "approval_id": approval_id, "vendor_id": vendor_id}
        _upsert(
            db, kind="vendor_confirmation", key=key, item=sku, trigger=trigger, material=trigger,
            expires=now + VENDOR_CASE_DAYS, now=now,
        )
    db.commit()


def weather_anomalies(context: dict[str, Any]) -> list[dict[str, Any]]:
    """Severe forecasts for configured locations, one per location."""
    found: dict[str, dict[str, Any]] = {}
    for source in context.get("sources", []):
        if source.get("source") != "openweathermap":
            continue
        for item in source.get("observations", []):
            # OpenWeather gives no observation time, so forecasts report freshness_unknown.
            if item.get("status") not in ("available", "freshness_unknown"):
                continue
            temperature = item.get("temperature_c")
            severe = SEVERE_CONDITIONS & set(item.get("conditions") or [])
            extreme = isinstance(temperature, (int, float)) and (temperature >= HOT_C or temperature <= COLD_C)
            location = str(item.get("location_id"))
            if (severe or extreme) and location not in found:
                found[location] = {
                    "source": "openweathermap", "location_id": location, "forecast_for": item.get("forecast_for"),
                    "conditions": sorted(item.get("conditions") or []), "temperature_c": temperature,
                }
    return list(found.values())


def trend_anomalies(context: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Keywords whose latest interest is 50% and 20 points above the earlier mean, by mapped SKU."""
    series: dict[tuple, list[dict[str, Any]]] = {}
    for source in context.get("sources", []):
        if source.get("source") != "apify_trends":
            continue
        for item in source.get("observations", []):
            if item.get("status") == "available" and isinstance(item.get("value"), (int, float)):
                key = (item.get("keyword"), item.get("geography"), item.get("comparison_group"))
                series.setdefault(key, []).append(item)
    found: dict[str, list[dict[str, Any]]] = {}
    for (keyword, geography, _), points in series.items():
        points.sort(key=lambda point: str(point.get("observed_at")))
        earlier = [point["value"] for point in points[:-1]][-28:]
        if len(earlier) < 7:
            continue
        latest, mean = points[-1], sum(earlier) / len(earlier)
        if latest["value"] >= mean * 1.5 and latest["value"] - mean >= 20:
            for mapping in latest.get("affected") or []:
                found.setdefault(mapping.get("sku"), []).append({
                    "source": "apify_trends", "keyword": keyword, "geography": geography,
                    "value": latest["value"], "earlier_mean": round(mean, 1), "observed_at": latest.get("observed_at"),
                })
    return found


def _open_demand(snapshot: OpenPurchaseOrders, sku: str) -> Decimal:
    return sum((
        max(sale.quantity - sale.shipped_quantity, Decimal(0))
        for sale in snapshot.demand.sales_lines if sale.item_number == sku
    ), Decimal(0))


def detect_demand_spikes(
    db: Session, scope: ManifestScope, previous: BusinessCentralOrderSnapshot | None, context: dict[str, Any], *,
    now: datetime | None = None,
) -> None:
    """Compare the snapshot read after a Business Central change with the one before it."""
    now = now or datetime.now(timezone.utc)
    current = latest_snapshot(db, scope)
    if previous is None or current is None or current.id == previous.id:
        return
    try:
        before = OpenPurchaseOrders.model_validate(previous.snapshot)
        after = OpenPurchaseOrders.model_validate(current.snapshot)
    except ValidationError:
        return
    if before.demand is None or after.demand is None:
        return
    weather, trends = weather_anomalies(context), trend_anomalies(context)
    if not weather and not trends:
        return
    planning = planning_items(db, scope)[0]
    _lock(db)
    for sku, item in planning.items():
        if sku not in before.demand.requested_items or sku not in after.demand.requested_items:
            continue
        anomalies = weather + trends.get(sku, [])
        old, new = _open_demand(before, sku), _open_demand(after, sku)
        added = new - old
        baseline = max(old, Decimal(item.safety_stock), Decimal(2 * item.weekly_demand), Decimal(1))
        if not anomalies or added <= 0 or added * 100 < baseline * spike_percent():
            continue
        trigger = {
            "previous_open_demand": f"{old.normalize():f}", "open_demand": f"{new.normalize():f}",
            "added_demand": f"{added.normalize():f}", "anomalies": anomalies,
        }
        _upsert(
            db, kind="demand_spike", key=f"demand_spike:{sku}", item=sku, trigger=trigger,
            material={k: trigger[k] for k in ("previous_open_demand", "open_demand")},
            expires=now + DEMAND_CASE_HOURS, now=now,
        )
    db.commit()


def _current_snapshot(db: Session, scope: ManifestScope, now: datetime) -> BusinessCentralOrderSnapshot:
    saved = latest_snapshot(db, scope)
    if saved is None or now - _aware(saved.fetched_at) > max_age():
        raise OptionDataError("There is no current Business Central snapshot.")
    return saved


def _bundle(
    db: Session, scope: ManifestScope, case: ExceptionCase, context: dict[str, Any], now: datetime,
) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    saved = _current_snapshot(db, scope, now)
    try:
        snapshot = OpenPurchaseOrders.model_validate(saved.snapshot)
    except ValidationError as error:
        raise OptionDataError("The saved Business Central snapshot is invalid.") from error
    impact: ItemImpact | None = None
    if case.kind == "delay":
        report = delay_impacts(db, scope, context, now=now)
        impact = next((row for row in report.items if row.item_number == case.item_number), None)
        if impact is None or not (impact.at_risk or impact.local_shortages):
            raise OptionDataError(report.reason or "The delay shortage can no longer be assessed.")
    manifests = [
        {
            "source_name": manifest.source_name, "manifest_id": manifest.manifest_id, "po_number": line.po_number,
            "po_line_no": line.po_line_no, "quantity": f"{line.allocated_qty.normalize():f}",
            "provider": line.tracker_provider, "shipment_reference": line.shipment_reference,
        }
        for manifest, _ in current_manifests(db, scope) if manifest.status == "active"
        for line in manifest.lines if line.status == "verified" and line.item_sku == case.item_number
    ]
    existing = find_open_proposal(db, case.item_number, exclude=case.trigger.get("approval_id"))
    proposal = None if existing is None else {
        "status": existing.status, "quantity": existing.payload.get("reorder_quantity"),
    }
    item_planning = planning_items(db, scope)[0].get(case.item_number)
    facts, options = build(
        case.kind, case.item_number, case.trigger, snapshot=snapshot, planning=item_planning, impact=impact,
        manifests=manifests, open_proposal=proposal, today=now.date(),
        order_priority=saved_priority(db, snapshot, case.item_number),
    )
    vendors = [vendor.vendor_id for vendor in item_planning.vendors] if item_planning else []
    lessons = relevant_lessons(db, case.item_number, [*vendors, case.trigger.get("vendor_id")])
    if lessons:
        facts["policy_lessons"] = lessons
    return facts, options, saved.id


def _needs_refresh(db: Session, scope: ManifestScope, case: ExceptionCase) -> bool:
    """A confirmation check is newer than the draft it concerns may be in the saved snapshot."""
    saved = latest_snapshot(db, scope)
    if case.kind != "vendor_confirmation" or case.error is not None:
        return False
    return saved is None or _aware(saved.fetched_at) < _aware(case.created_at)


def analyze_queued(
    session_factory: Callable[[], Session], *, refresh: Refresh | None = None, now: datetime | None = None,
) -> int:
    """Cost and rank every queued case. Returns how many became ready for a decision."""
    now = now or datetime.now(timezone.utc)
    scope = manifest_scope_from_env()
    with session_factory() as db:
        for case in db.scalars(select(ExceptionCase).where(ExceptionCase.status.in_(LIVE))):
            if _aware(case.expires_at) <= now:
                case.status = "expired"
            elif case.status == "analyzing" and now - _aware(case.claimed_at) > STALE_ANALYSIS:
                case.status = "queued"
        db.commit()
        queued = list(db.scalars(
            select(ExceptionCase.id).where(ExceptionCase.status == "queued").order_by(ExceptionCase.created_at)
        ))
    ready = 0
    for case_id in queued:
        try:
            ready += _analyze(session_factory, scope, case_id, refresh=refresh, now=now)
        except Exception:
            # Left as analyzing, so it is tried again once the claim is stale.
            logger.exception("Could not analyze exception %s", case_id)
    return ready


def _snapshot_to_rank(db: Session, scope: ManifestScope, case: ExceptionCase) -> OpenPurchaseOrders | None:
    """The snapshot whose orders need a priority before options are built, for delay cases."""
    if case.kind != "delay" or not order_priority_enabled():
        return None
    saved = latest_snapshot(db, scope)
    try:
        return OpenPurchaseOrders.model_validate(saved.snapshot) if saved else None
    except ValidationError:
        return None


def _analyze(
    session_factory: Callable[[], Session], scope: ManifestScope, case_id: str, *,
    refresh: Refresh | None, now: datetime,
) -> int:
    with session_factory() as db:
        # Conditional, so replicas never ask the model about the same case twice.
        claimed = db.execute(
            update(ExceptionCase).where(ExceptionCase.id == case_id, ExceptionCase.status == "queued")
            .values(status="analyzing", claimed_at=now).execution_options(synchronize_session=False)
        )
        db.commit()
        if claimed.rowcount != 1:
            return 0
        case = db.get(ExceptionCase, case_id)
        signature = case.signature
        if refresh is not None and _needs_refresh(db, scope, case):
            try:
                refresh(db, {case.item_number})
            except Exception as error:
                logger.warning("Could not refresh Business Central for an exception: %s", error)
                db.rollback()
        item, snapshot = case.item_number, _snapshot_to_rank(db, scope, case)
    if snapshot is not None:
        ensure_ranked(session_factory, snapshot, item)
    with session_factory() as db:
        case = db.get(ExceptionCase, case_id)
        try:
            facts, options, _ = _bundle(db, scope, case, get_latest(db), now)
        except OptionDataError as error:
            case.status, case.error = "queued", str(error)
            db.commit()
            return 0
    # The session is closed while the model thinks.
    result = trade_off_graph.invoke({"facts": facts, "options": options})
    with session_factory() as db:
        saved = db.execute(
            update(ExceptionCase)
            .where(
                ExceptionCase.id == case_id, ExceptionCase.status == "analyzing",
                ExceptionCase.signature == signature,
            )
            .values(
                status="open", facts=facts, options=result["options"], analysis=result["analysis"],
                version=_hash(options), error=None,
            )
            .execution_options(synchronize_session=False)
        )
        db.commit()
        return saved.rowcount


def decide(
    db: Session, scope: ManifestScope, case_id: str, choice: str, version: str, user: str, *,
    context: dict[str, Any], now: datetime | None = None,
) -> ExceptionCase:
    now = now or datetime.now(timezone.utc)
    case = db.get(ExceptionCase, case_id)
    if case is None:
        raise HTTPException(status_code=404, detail="Exception not found")
    if case.status != "open" or _aware(case.expires_at) <= now:
        raise HTTPException(status_code=409, detail=f"This exception is {case.status if case.status != 'open' else 'expired'}")
    if case.version != version:
        raise HTTPException(status_code=409, detail="The figures changed. Review the options again.")
    # The choice is checked against current data, not against what was true when it was ranked.
    try:
        _, current, snapshot_id = _bundle(db, scope, case, context, now)
    except OptionDataError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    if _hash(current) != case.version:
        case.status = "queued"
        db.commit()
        raise HTTPException(status_code=409, detail="The figures changed. They are being ranked again.")
    option = next(option for option in case.options if option["key"] == choice)
    if not option["feasible"]:
        raise HTTPException(status_code=422, detail=f"Option {choice} is not possible: {option['explanation']}")

    claimed = db.execute(
        update(ExceptionCase)
        .where(ExceptionCase.id == case_id, ExceptionCase.status == "open", ExceptionCase.version == version)
        .values(status="decided", choice=choice, decided_by=user, decided_at=now)
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        db.rollback()
        raise HTTPException(status_code=409, detail="The exception was already decided")
    if choice == "A":
        lock_item_location(db, case.item_number, "")
        if find_open_proposal(db, case.item_number, exclude=case.trigger.get("approval_id")) is not None:
            db.rollback()
            raise HTTPException(
                status_code=409, detail="A proposal for this item is already open. See the approval queue.",
            )
        approval = purchase_proposal(
            case.item_number, case.facts["unit"], option, title=f"Exception cover: {case.item_number}",
            reason=(
                f"chosen as option A for a {case.kind.replace('_', ' ')} exception. "
                f"Delivery cost {option['currency']} {option['delivery_cost']:.2f} is not in the order total."
            ),
            snapshot_id=snapshot_id,
            extra={"exception_case_id": case.id, "policy_lessons": case.facts.get("policy_lessons", [])},
        )
        db.add(approval)
        db.flush()
        db.execute(update(ExceptionCase).where(ExceptionCase.id == case_id).values(approval_id=approval.id))
    db.commit()
    db.refresh(case)
    return case


def list_cases(db: Session) -> list[ExceptionCase]:
    """Cases still to decide, then the latest twenty others."""
    cases = db.scalars(select(ExceptionCase).order_by(ExceptionCase.created_at.desc()).limit(200)).all()
    return [case for case in cases if case.status in LIVE] + [case for case in cases if case.status not in LIVE][:20]


async def exception_loop(session_factory: Callable[[], Session], refresh: Refresh) -> None:
    if not enabled():
        return

    def check_delays() -> None:
        with session_factory() as db:
            detect_delays(db, manifest_scope_from_env(), get_latest(db))

    await asyncio.sleep(START_SECONDS)
    poll = 0
    while True:
        steps: list[Callable[[], Any]] = [
            lambda: run_agent_job("orchestrator", lambda: analyze_queued(session_factory, refresh=refresh)),
        ]
        if poll % DELAY_CHECK_EVERY == 0:
            steps.insert(0, lambda: run_agent_job("demand_inventory", check_delays))
        for step in steps:
            try:
                await asyncio.to_thread(step)
            except Exception:
                logger.exception("Exception strategy step failed")
        poll += 1
        await asyncio.sleep(POLL_SECONDS)
