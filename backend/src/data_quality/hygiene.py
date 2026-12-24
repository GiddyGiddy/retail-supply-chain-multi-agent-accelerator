"""Watch for data that quietly distorts planning, and propose exact fixes to a person.

Four checks: draft purchase orders nobody has touched, which still count as incoming supply;
manifest rows failing on a unit or an unmapped carrier; and writes or runs left stuck in the
app's own audit records. Code finds them and builds every candidate fix; the model picks and
explains. Nothing is changed in Business Central or the configuration. The one action offered
here submits a corrected manifest revision when a person asks.
"""

import asyncio
import csv
import hashlib
import io
import json
import logging
import os
import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from agents.data_quality.hygiene_agent import assess
from agents.data_quality.manifest import ManifestSubmission
from agents.data_quality.resolvers import carrier_slugs, norm_key
from agents.graph.workflow import run_agent_job
from src.data_quality.allocation_validation import latest_snapshot, unit_aliases, validate_allocations
from src.orchestrator.decision_cards import planning_items
from src.orchestrator.exception_options import OptionDataError, order_position, receipts_without
from src.integrations.business_central_reader import (
    BusinessCentralReadError, DraftOrderView, OpenPurchaseOrders,
)
from src.data_quality.manifests import (
    ManifestConflict, ManifestScope, Resolves, current_manifests, manifest_scope_from_env, resolve_manifest,
    submit_manifest,
)
from src.models import (
    HygieneFinding, HygieneRun, NegotiationCase, PurchaseOrderDispatch, PurchaseOrderDispatchAttempt,
    ReplenishmentRun, ShipmentManifest, ShipmentManifestLine, VendorConfirmationCheck,
)
from src.netting import ZERO, dated, shortfalls
from src.demand_inventory.replenishment import deficit
from src.procurement_vendor.vendor_confirmation import PIECE_UNITS

logger = logging.getLogger(__name__)

START_SECONDS = 120
CHECK_SECONDS = 600
DISMISS_DAYS = 30
STUCK_AFTER = timedelta(hours=24)
NEGOTIATION_WAITING = timedelta(days=2)
MAX_ASSESSED = 20
MAX_TRACKING_LOOKUPS = 3
# Widely used carrier codes and their AfterShip slugs; offered as a guess a person confirms.
COMMON_SLUGS = {
    "UPS": "ups", "UPSN": "ups", "FDEG": "fedex", "FDEN": "fedex", "FEDEX": "fedex", "FDX": "fedex",
    "USPS": "usps", "DHL": "dhl",
}
UPS_TRACKING = re.compile(r"1Z[A-Z0-9]{16}")
_CSV_COLUMNS = (
    "allocation_id", "po_number", "po_line_no", "item_sku", "gtin", "allocated_qty", "uom", "transport_mode",
    "carrier_scac", "master_bol_or_tracking", "container_or_sscc", "tracker_provider", "etd_utc",
)


def enabled() -> bool:
    return os.getenv("HYGIENE_ENABLED", "").strip().lower() == "true"


def _setting(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        return default
    return value if low <= value <= high else default


def stale_days() -> int:
    return _setting("STALE_DRAFT_DAYS", 14, 1, 365)


def interval_hours() -> int:
    return _setting("HYGIENE_INTERVAL_HOURS", 24, 1, 168)


@dataclass
class Sources:
    """Read-only lookups outside the database; None when a system is not configured."""

    draft_orders: Callable[[], list[DraftOrderView]] | None = None
    item_units: Callable[[set[str]], dict[str, dict[str, Decimal]]] | None = None
    aftership_slugs: Callable[[str], set[str]] | None = None


def _aware(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo:
        return value
    return value.replace(tzinfo=timezone.utc)


def _number(value: Decimal) -> str:
    return f"{value.normalize():f}"


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _candidate(candidate_id: str, title: str, **details: Any) -> dict[str, Any]:
    return {"id": candidate_id, "title": title, **details}


def _finding(
    kind: str, key: str, title: str, evidence: dict[str, Any], candidates: list[dict[str, Any]],
    *, severity: int = 1, material: Any = None,
) -> dict[str, Any]:
    return {
        "kind": kind, "key": key[:200], "title": title[:300], "evidence": evidence, "candidates": candidates,
        "severity": severity,
        # What has to change before the model looks again or a dismissal stops applying.
        "signature": _hash([material if material is not None else evidence, candidates]),
    }


# Stale drafts

def _app_activity(db: Session) -> dict[str, dict[str, Any]]:
    """What the app recorded about each draft it created, by Business Central order number."""
    records: dict[str, dict[str, Any]] = {}
    rows = db.execute(
        select(PurchaseOrderDispatch, PurchaseOrderDispatchAttempt)
        .join(PurchaseOrderDispatchAttempt, PurchaseOrderDispatchAttempt.approval_id == PurchaseOrderDispatch.approval_id)
        .where(PurchaseOrderDispatchAttempt.erp_order_number.is_not(None))
    ).all()
    for dispatch, attempt in rows:
        record = records.setdefault(attempt.erp_order_number, {
            "approval_id": dispatch.approval_id, "approved_at": _aware(dispatch.approved_at),
            "sent_at": _aware(attempt.started_at), "confirmation": "none", "events": [],
        })
        record["events"] += [_aware(dispatch.approved_at), _aware(attempt.started_at)]
        check = db.scalar(
            select(VendorConfirmationCheck).where(VendorConfirmationCheck.approval_id == dispatch.approval_id)
            .order_by(VendorConfirmationCheck.checked_at.desc()).limit(1)
        )
        if check is not None:
            record["confirmation"] = check.result.get("verdict", "check")
            record["events"].append(_aware(check.checked_at))
        case = db.scalar(
            select(NegotiationCase).where(NegotiationCase.approval_id == dispatch.approval_id)
            .order_by(NegotiationCase.received_at.desc()).limit(1)
        )
        if case is not None:
            record["confirmation"] = "negotiated" if case.status == "executed" else "reply received"
            record["events"] += [_aware(case.received_at), _aware(case.executed_at)]
    return records


def _without(snapshot: OpenPurchaseOrders, po_number: str) -> OpenPurchaseOrders:
    demand = snapshot.demand
    return snapshot.model_copy(update={
        "orders": [order for order in snapshot.orders if order.number != po_number],
        "demand": demand.model_copy(update={
            "unreleased_receipts": [line for line in demand.unreleased_receipts if line.order_number != po_number],
        }),
    })


def _impact(
    item: str, po_number: str, quantity: Decimal, snapshot: OpenPurchaseOrders | None, planning: dict[str, Any],
    today: date,
) -> dict[str, Any]:
    """Units missing that this draft hides, as replenishment or, for unplanned items, open sales see it."""
    result = {"item": item, "counted_as_incoming": _number(quantity), "hidden_shortage": None, "basis": None}
    if snapshot is None or snapshot.demand is None:
        return result
    if item in planning:
        with_draft = deficit(planning[item], snapshot, today)
        without = deficit(planning[item], _without(snapshot, po_number), today)
        if with_draft is not None and without is not None:
            return {**result, "hidden_shortage": max(without - with_draft, 0), "basis": "replenishment"}
    try:
        position = order_position(item, snapshot, None, today)
    except OptionDataError:
        return result

    def short(supply: list) -> Decimal:
        return sum(shortfalls(position.on_hand, supply, position.demand), ZERO)

    hidden = short(receipts_without(position, po_number, today)) - short(receipts_without(position, None, today))
    return {**result, "hidden_shortage": int(max(hidden, ZERO)), "basis": "open sales"}


def stale_drafts(
    db: Session, drafts: list[DraftOrderView], snapshot: OpenPurchaseOrders | None, planning: dict[str, Any],
    *, now: datetime,
) -> list[dict[str, Any]]:
    records = _app_activity(db)
    today, limit = now.date(), stale_days()
    findings = []
    for draft in drafts:
        record = records.get(draft.number)
        events = [_aware(draft.last_modified)] + (record["events"] if record else [])
        if draft.order_date and draft.order_date.year > 1:
            events.append(datetime.combine(draft.order_date, datetime.min.time(), timezone.utc))
        last = max((event for event in events if event is not None), default=None)
        if last is None:
            continue
        idle = (now - last).days
        dates = [day for line in draft.lines if (day := dated(line.expected_receipt_date))]
        overdue = bool(dates) and min(dates) < today - timedelta(days=7)
        if idle < limit and not (overdue and idle >= 7):
            continue
        quantities: dict[str, Decimal] = {}
        for line in draft.lines:
            quantities[line.item_number] = quantities.get(line.item_number, ZERO) + (
                line.quantity - line.received_quantity
            )
        impact = [
            _impact(item, draft.number, quantity, snapshot, planning, today)
            for item, quantity in sorted(quantities.items())
        ]
        hidden = any(row["hidden_shortage"] for row in impact)
        confirmation = record["confirmation"] if record else "none"
        delete = _candidate("delete", "Delete the draft in Business Central")
        keep = _candidate("keep", "Keep it; it is still wanted")
        if confirmation in ("matches", "negotiated"):
            candidates = [_candidate("release", "Release the order in Business Central"), keep, delete]
        else:
            candidates = [delete, _candidate("chase", "Ask the supplier before deleting"), keep]
        evidence = {
            "po_number": draft.number, "bc_status": draft.status, "vendor": draft.vendor_number,
            "idle_days": idle, "last_activity": last.date().isoformat(),
            "earliest_expected": min(dates).isoformat() if dates else None, "overdue": overdue,
            "created_by_app": record is not None, "vendor_confirmation": confirmation, "impact": impact,
        }
        findings.append(_finding(
            "stale_draft", f"stale_draft:{draft.number}",
            f"Draft {draft.number} has had no activity for {idle} days" + (" and hides a shortage" if hidden else ""),
            evidence, candidates, severity=2 if hidden else 1,
            material=[draft.number, confirmation, [row["hidden_shortage"] for row in impact], overdue],
        ))
    return findings


# Manifest diagnostics

def _snapshot_lines(snapshot: OpenPurchaseOrders | None) -> dict[tuple[str, int], Any]:
    if snapshot is None:
        return {}
    return {
        (norm_key(order.number), line.sequence): line
        for order in snapshot.orders for line in order.lines if line.sequence is not None
    }


def _current_lines(db: Session, scope: ManifestScope) -> list[tuple[ShipmentManifest, ShipmentManifestLine]]:
    return [
        (manifest, line)
        for manifest, _ in current_manifests(db, scope) if manifest.status == "active" for line in manifest.lines
    ]


def _history(
    db: Session, scope: ManifestScope, manifest: ShipmentManifest, item: str,
) -> list[dict[str, str]]:
    """Units the same supplier or source used for this item in rows that passed validation."""
    same_supplier = (
        ShipmentManifest.supplier_code == manifest.supplier_code if manifest.supplier_code
        else ShipmentManifest.source_name == manifest.source_name
    )
    rows = db.execute(
        select(ShipmentManifest.manifest_id, ShipmentManifestLine.uom)
        .join(ShipmentManifestLine, ShipmentManifestLine.manifest_pk == ShipmentManifest.id)
        .where(
            ShipmentManifest.tenant_id == scope.tenant_id, ShipmentManifest.company_id == scope.company_id,
            ShipmentManifest.environment == scope.environment, ShipmentManifest.id != manifest.id,
            same_supplier, ShipmentManifestLine.item_sku == item, ShipmentManifestLine.status == "verified",
        ).order_by(ShipmentManifest.received_at.desc()).limit(20)
    ).all()
    return [{"manifest_id": manifest_id, "unit": norm_key(uom)} for manifest_id, uom in rows]


def _alias_is_safe(unit: str, bc_unit: str, units: dict[str, dict[str, Decimal]]) -> bool:
    """Aliases apply to every item, so the two codes must never mean different amounts."""
    if unit_aliases().get(unit) not in (None, bc_unit):
        return False
    return all(row[unit] == row[bc_unit] for row in units.values() if unit in row and bc_unit in row)


def _alias_patch(unit: str, bc_unit: str) -> dict[str, str]:
    return {"variable": "ALLOCATION_UOM_ALIASES", "value": json.dumps({**unit_aliases(), unit: bc_unit})}


def _corrected_csv(manifest: ShipmentManifest, changes: dict[str, dict[str, str]]) -> str:
    """The whole manifest as CSV with the changed rows, since a revision replaces every row."""
    output = io.StringIO()
    writer = csv.DictWriter(output, _CSV_COLUMNS, lineterminator="\n")
    writer.writeheader()
    for line in sorted(manifest.lines, key=lambda row: row.source_allocation_id):
        ocean = line.transport_mode == "ocean"
        etd = _aware(line.etd)
        row = {
            "allocation_id": line.source_allocation_id, "po_number": line.po_number,
            "po_line_no": line.po_line_no, "item_sku": line.item_sku, "gtin": line.gtin or "",
            "allocated_qty": _number(line.allocated_qty), "uom": line.uom, "transport_mode": line.transport_mode,
            "carrier_scac": line.carrier_code,
            "master_bol_or_tracking": (line.master_bol if ocean else line.tracking_number) or "",
            "container_or_sscc": (line.container_number if ocean else line.sscc) or "",
            "tracker_provider": line.tracker_provider, "etd_utc": etd.isoformat() if etd else "",
        }
        writer.writerow({**row, **changes.get(line.source_allocation_id, {})})
    return output.getvalue()


def _correction(
    manifest: ShipmentManifest, lines: list[ShipmentManifestLine], candidate_id: str, title: str,
    change: Callable[[ShipmentManifestLine], dict[str, str]],
) -> dict[str, Any]:
    changes = {line.source_allocation_id: change(line) for line in lines}
    return _candidate(
        candidate_id, title, manifest_pk=manifest.id, revision=manifest.revision,
        changes=[
            {
                "allocation_id": line.source_allocation_id,
                "from": {
                    "quantity": _number(line.allocated_qty), "unit": line.uom, "carrier": line.carrier_code,
                },
                "to": changes[line.source_allocation_id],
            }
            for line in lines
        ],
        csv=_corrected_csv(manifest, changes),
    )


def unit_findings(
    db: Session, scope: ManifestScope, snapshot: OpenPurchaseOrders | None,
    read_units: Callable[[set[str]], dict[str, dict[str, Decimal]]] | None, unavailable: list[str],
) -> list[dict[str, Any]]:
    index = _snapshot_lines(snapshot)
    current = _current_lines(db, scope)
    groups: dict[tuple, list] = {}
    for manifest, line in current:
        bc = index.get((norm_key(line.po_number), line.po_line_no))
        if "unit_mismatch" in (line.validation_reasons or []) and bc is not None and bc.unit_of_measure:
            key = (manifest.id, norm_key(line.uom), norm_key(bc.unit_of_measure), line.item_sku)
            groups.setdefault(key, []).append((manifest, line, bc))
    if not groups:
        return []
    units: dict[str, dict[str, Decimal]] = {}
    if read_units is not None:
        # Every item on an open order, not just the failing ones: an alias applies to all of them.
        items = {line.item_number for line in index.values()}
        items |= {bc.item_number for rows in groups.values() for _, _, bc in rows}
        try:
            units = read_units(items)
        except BusinessCentralReadError as error:
            unavailable.append(f"Unit conversions (needs extension 1.3): {error}")
    else:
        unavailable.append("Unit conversions: publish extension 1.3 and enable BC_PLANNING_API_ENABLED.")

    findings = []
    for (_, unit, bc_unit, item), rows in groups.items():
        manifest, bc = rows[0][0], rows[0][2]
        lines = [line for _, line, _ in rows]
        conversions = units.get(item, {})
        history = _history(db, scope, manifest, item)
        claimed = sum((line.allocated_qty for line in lines), ZERO)
        open_quantity = bc.quantity - bc.received_quantity
        candidates = []
        factor = conversions[unit] / conversions[bc_unit] if unit in conversions and bc_unit in conversions else None

        def convert(line: ShipmentManifestLine, ratio: Decimal) -> dict[str, str]:
            return {"allocated_qty": _number(line.allocated_qty * ratio), "uom": bc.unit_of_measure}

        alias_title = f'Treat {unit} as {bc_unit}: set ALLOCATION_UOM_ALIASES'
        if factor == 1 and _alias_is_safe(unit, bc_unit, units):
            candidates.append(_candidate(
                "alias", alias_title, patch=_alias_patch(unit, bc_unit),
                basis=f"Business Central defines 1 {unit} = 1 {bc_unit} for {item}.",
            ))
        elif factor is None and unit in PIECE_UNITS and bc_unit in PIECE_UNITS and _alias_is_safe(unit, bc_unit, units):
            candidates.append(_candidate(
                "alias", alias_title, patch=_alias_patch(unit, bc_unit), basis="Both are common codes for one piece.",
            ))
        if factor is not None and claimed * factor <= bc.quantity:
            candidates.append(_correction(
                manifest, lines, "convert",
                f"Correct the manifest: convert {unit} to {bc.unit_of_measure} at {_number(factor)} each",
                lambda line, ratio=factor: convert(line, ratio),
            ))
        if factor is None and bc_unit in conversions:
            # A unit Business Central does not know: see which of the item's units makes the numbers fit.
            for code, per_unit in sorted(conversions.items()):
                ratio = per_unit / conversions[bc_unit]
                if ratio != 1 and claimed * ratio == open_quantity:
                    candidates.append(_correction(
                        manifest, lines, f"convert_as_{code}",
                        f"Correct the manifest: read {unit} as {code} ({_number(ratio)} {bc.unit_of_measure})",
                        lambda line, ratio=ratio: convert(line, ratio),
                    ))
        if factor is None and any(row["unit"] == bc_unit for row in history) and claimed <= bc.quantity:
            candidates.append(_correction(
                manifest, lines, "rename_unit",
                f"Correct the manifest: the unit is {bc.unit_of_measure}, as in earlier rows from this supplier",
                lambda line: {"uom": bc.unit_of_measure},
            ))
        candidates.append(_candidate("ask_supplier", "Ask the supplier which unit the quantity is in"))
        evidence = {
            "manifest": manifest.manifest_id, "source": manifest.source_name, "supplier": manifest.supplier_code,
            "item": item, "manifest_unit": unit, "bc_order_unit": bc_unit, "claimed": _number(claimed),
            "open_quantity": _number(open_quantity),
            "item_units": {code: _number(value) for code, value in conversions.items()},
            "earlier_rows": history,
        }
        findings.append(_finding(
            "unit_mismatch", f"unit_mismatch:{manifest.id}:{item}:{unit}",
            f"Manifest {manifest.manifest_id}: {item} is in {unit} but ordered in {bc_unit}",
            evidence, candidates, material=[unit, bc_unit, _number(claimed), manifest.revision],
        ))
    return findings


def carrier_findings(
    db: Session, scope: ManifestScope, lookup: Callable[[str], set[str]] | None,
) -> list[dict[str, Any]]:
    mapping = carrier_slugs()
    groups: dict[str, list] = {}
    for manifest, line in _current_lines(db, scope):
        if line.resolution_reason == "carrier_unmapped" and norm_key(line.carrier_code) not in mapping:
            groups.setdefault(norm_key(line.carrier_code), []).append((manifest, line))
    findings = []
    for code, rows in sorted(groups.items()):
        numbers = list(dict.fromkeys(line.tracking_number for _, line in rows if line.tracking_number))
        seen: dict[str, list[str]] = {}
        if lookup is not None:
            for number in numbers[:MAX_TRACKING_LOOKUPS]:
                for slug in lookup(number):
                    seen.setdefault(slug, []).append(number)

        def patch(slug: str) -> dict[str, str]:
            return {"variable": "SHIPMENT_CARRIER_SLUGS", "value": json.dumps({**mapping, code: slug})}

        candidates = [
            _candidate(f"slug_{slug}", f"Map {code} to {slug}: set SHIPMENT_CARRIER_SLUGS", patch=patch(slug),
                       basis=f"AfterShip already tracks {', '.join(found)} under {slug}.")
            for slug, found in sorted(seen.items(), key=lambda pair: -len(pair[1]))
        ]
        if numbers and all(UPS_TRACKING.fullmatch(number.upper()) for number in numbers) and "ups" not in seen:
            candidates.append(_candidate(
                "slug_ups", f"Map {code} to ups: set SHIPMENT_CARRIER_SLUGS", patch=patch("ups"),
                basis="The tracking numbers have the UPS 1Z format.",
            ))
        common = COMMON_SLUGS.get(code)
        if common and all(c["id"] != f"slug_{common}" for c in candidates):
            candidates.append(_candidate(
                f"slug_{common}", f"Map {code} to {common}: set SHIPMENT_CARRIER_SLUGS", patch=patch(common),
                basis=f"{code} is a common code for this carrier; check a tracking number on their site.",
            ))
        # A code this supplier used elsewhere that is already mapped to the same carrier.
        for slug in seen:
            known = next((other for other, value in mapping.items() if value == slug), None)
            manifest = rows[0][0]
            if known:
                mine = [line for m, line in rows if m.id == manifest.id]
                candidates.append(_correction(
                    manifest, mine, f"recode_{known}",
                    f"Correct the manifest: use carrier code {known}, already mapped to {slug}",
                    lambda line, known=known: {"carrier_scac": known},
                ))
        candidates.append(_candidate("ask_supplier", "Ask the supplier which carrier this is"))
        evidence = {
            "carrier_code": code, "tracking_numbers": numbers[:5], "rows": len(rows),
            "manifests": sorted({manifest.manifest_id for manifest, _ in rows}),
            "aftership_matches": seen, "configured_mapping": mapping,
        }
        findings.append(_finding(
            "carrier_unmapped", f"carrier_unmapped:{code}", f"Carrier code {code} is not mapped for tracking",
            evidence, candidates, material=[code, sorted(seen), len(rows)],
        ))
    return findings


# The app's own audit records

def stuck_operations(db: Session, *, now: datetime) -> list[dict[str, Any]]:
    review = [_candidate("review", "Check it and close it out in the approval queue")]
    findings = []
    rows = db.execute(
        select(PurchaseOrderDispatch, PurchaseOrderDispatchAttempt)
        .join(PurchaseOrderDispatchAttempt, PurchaseOrderDispatchAttempt.approval_id == PurchaseOrderDispatch.approval_id)
        .where(PurchaseOrderDispatch.status.in_(("in_progress", "needs_review", "recovery_in_progress")))
    ).all()
    for dispatch, attempt in rows:
        started = _aware(attempt.started_at)
        if now - started < STUCK_AFTER:
            continue
        evidence = {
            "reference": dispatch.reference, "status": dispatch.status, "since": started.date().isoformat(),
            "order_number": attempt.erp_order_number,
        }
        findings.append(_finding(
            "stuck_operation", f"dispatch:{dispatch.approval_id}",
            f"Purchase order send {dispatch.reference} is still {dispatch.status.replace('_', ' ')}",
            evidence, review, severity=2,
        ))
    runs = db.scalars(select(ReplenishmentRun).order_by(ReplenishmentRun.started_at.desc()).limit(3)).all()
    if len(runs) == 3 and all(run.status == "failed" for run in runs):
        reason = str((runs[0].report or {}).get("reason") or "")[:200]
        findings.append(_finding(
            "stuck_operation", "replenishment:failing", "The last three replenishment runs failed",
            {"latest_reason": reason}, [_candidate("review", "Fix the cause shown and run replenishment again")],
            severity=2, material=reason,
        ))
    waiting = db.scalars(select(NegotiationCase).where(NegotiationCase.status == "needs_review")).all()
    for case in waiting:
        if now - _aware(case.created_at) >= NEGOTIATION_WAITING:
            findings.append(_finding(
                "stuck_operation", f"negotiation:{case.id}",
                f"A supplier reply about {case.po_number} has waited for a person",
                {"po_number": case.po_number, "reason": case.error}, [_candidate("review", "Handle or dismiss it")],
            ))
    return findings


# Running and recording

def _collect(
    db: Session, scope: ManifestScope, sources: Sources, refresh: Callable[[Session, set[str]], Any] | None,
    unavailable: list[str], now: datetime,
) -> tuple[list[dict[str, Any]], set[str]]:
    """The current findings and the kinds that were actually checked."""
    drafts: list[DraftOrderView] | None = None
    if sources.draft_orders is not None:
        try:
            drafts = sources.draft_orders()
        except BusinessCentralReadError as error:
            unavailable.append(f"Draft orders: {error}")
    else:
        unavailable.append("Draft orders: Business Central reading is not configured.")
    if drafts and refresh is not None:
        try:
            refresh(db, {line.item_number for draft in drafts for line in draft.lines})
        except Exception as error:
            logger.warning("Could not refresh Business Central for the watchdog: %s", error)
            db.rollback()
    saved = latest_snapshot(db, scope)
    try:
        snapshot = OpenPurchaseOrders.model_validate(saved.snapshot) if saved else None
    except ValidationError:
        snapshot = None
    findings = stuck_operations(db, now=now)
    checked = {"stuck_operation", "unit_mismatch", "carrier_unmapped"}
    findings += unit_findings(db, scope, snapshot, sources.item_units, unavailable)
    findings += carrier_findings(db, scope, sources.aftership_slugs)
    if drafts is not None:
        findings += stale_drafts(db, drafts, snapshot, planning_items(db, scope)[0], now=now)
        checked.add("stale_draft")
    return findings, checked


def _record(db: Session, findings: list[dict[str, Any]], checked: set[str], now: datetime) -> list[HygieneFinding]:
    """Keep one live entry per problem and close the ones no longer found. Returns the new or changed."""
    existing: dict[str, HygieneFinding] = {}
    for row in db.scalars(select(HygieneFinding).order_by(HygieneFinding.created_at)):
        existing[row.key] = row
    changed = []
    for found in findings:
        row = existing.get(found["key"])
        same = row is not None and row.signature == found["signature"]
        if row is not None and row.status == "dismissed" and same and _aware(row.snooze_until) > now:
            continue
        if row is None or row.status != "open":
            row = HygieneFinding(key=found["key"], kind=found["kind"], status="open", created_at=now)
            db.add(row)
            same = False
        row.title, row.severity, row.evidence = found["title"], found["severity"], found["evidence"]
        row.candidates, row.signature, row.updated_at = found["candidates"], found["signature"], now
        if not same:
            row.choice, row.explanation, row.source = found["candidates"][0]["id"], None, "rules"
            changed.append(row)
    keys = {found["key"] for found in findings}
    for key, row in existing.items():
        if row.status == "open" and row.kind in checked and key not in keys:
            row.status, row.updated_at = "resolved", now
    db.commit()
    return changed


def run(
    session_factory: Callable[[], Session], sources: Sources, *,
    refresh: Callable[[Session, set[str]], Any] | None = None, now: datetime | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    scope = manifest_scope_from_env()
    unavailable: list[str] = []
    with session_factory() as db:
        findings, checked = _collect(db, scope, sources, refresh, unavailable, now)
        changed = _record(db, findings, checked, now)
        # Only new or changed findings are sent, the most severe first.
        payload = [
            {"id": row.id, "kind": row.kind, "title": row.title, "evidence": row.evidence,
             "candidates": [{k: v for k, v in c.items() if k != "csv"} for c in row.candidates]}
            for row in sorted(changed, key=lambda row: -row.severity)[:MAX_ASSESSED]
        ]
    answers = assess(payload)
    with session_factory() as db:
        for finding_id, (choice, explanation) in answers.items():
            row = db.get(HygieneFinding, finding_id)
            if row is not None:
                row.choice, row.explanation, row.source = choice, explanation, "llm"
        db.commit()
        open_count = len(db.scalars(select(HygieneFinding.id).where(HygieneFinding.status == "open")).all())
    return {"open": open_count, "new_or_changed": len(changed), "unavailable": unavailable}


def run_slot(
    session_factory: Callable[[], Session], run_once: Callable[[], dict[str, Any]], *, now: datetime | None = None,
    slot: str | None = None,
) -> dict[str, Any] | None:
    """Run once per interval; the slot is reserved first so replicas do not repeat it."""
    now = now or datetime.now(timezone.utc)
    hours = interval_hours()
    elapsed = int(now.timestamp() // 3600)
    slot = slot or f"S{elapsed // hours * hours}"
    with session_factory() as db:
        db.add(HygieneRun(slot=slot, started_at=now))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return None
    try:
        report = run_once()
    except Exception:
        logger.exception("Data hygiene run failed")
        report = {"unavailable": ["The run failed; check the logs."]}
    with session_factory() as db:
        row = db.get(HygieneRun, slot)
        row.report, row.finished_at = report, datetime.now(timezone.utc)
        db.commit()
    return report


def overview(db: Session) -> dict[str, Any]:
    rows = db.scalars(select(HygieneFinding).order_by(HygieneFinding.updated_at.desc()).limit(200)).all()
    live = sorted((row for row in rows if row.status == "open"), key=lambda row: -row.severity)
    last = db.scalar(select(HygieneRun).order_by(HygieneRun.started_at.desc()).limit(1))
    return {
        "enabled": enabled(), "interval_hours": interval_hours(),
        "last_run": None if last is None else {
            "started_at": _aware(last.started_at), "report": last.report,
        },
        "findings": live + [row for row in rows if row.status != "open"][:20],
    }


def _open_finding(db: Session, finding_id: str) -> HygieneFinding:
    finding = db.get(HygieneFinding, finding_id)
    if finding is None:
        raise HTTPException(status_code=404, detail="Finding not found")
    if finding.status != "open":
        raise HTTPException(status_code=409, detail=f"This finding is {finding.status}")
    return finding


def dismiss(db: Session, finding_id: str, user: str, *, now: datetime | None = None) -> HygieneFinding:
    now = now or datetime.now(timezone.utc)
    finding = _open_finding(db, finding_id)
    finding.status, finding.closed_by, finding.updated_at = "dismissed", user, now
    finding.snooze_until = now + timedelta(days=DISMISS_DAYS)
    db.commit()
    return finding


def apply_correction(
    db: Session, finding_id: str, candidate_id: str, user: str, *, scope: ManifestScope,
    resolver: AbstractContextManager[Resolves],
) -> HygieneFinding:
    """Submit the proposed manifest revision, then resolve and validate it like any other."""
    finding = _open_finding(db, finding_id)
    candidate = next((c for c in finding.candidates if c["id"] == candidate_id and "csv" in c), None)
    if candidate is None:
        raise HTTPException(status_code=422, detail="This fix is a configuration change or a manual step")
    manifest = db.get(ShipmentManifest, candidate["manifest_pk"])
    if manifest is None or manifest.revision != candidate["revision"]:
        raise HTTPException(status_code=409, detail="The manifest changed since this was proposed. Run the check again.")
    submission = ManifestSubmission(
        source_type=manifest.source_type, source_name=manifest.source_name, manifest_id=manifest.manifest_id,
        revision=manifest.revision + 1, csv=candidate["csv"],
    )
    try:
        created, _ = submit_manifest(db, scope, submission, user)
    except (ManifestConflict, ValueError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    with resolver as lookup:
        try:
            resolve_manifest(db, scope, created.id, lookup)
        except (ManifestConflict, ValueError) as error:
            logger.warning("The corrected manifest could not be resolved yet: %s", error)
    validate_allocations(db, scope)
    finding = db.get(HygieneFinding, finding_id)
    finding.status, finding.closed_by, finding.choice = "resolved", user, candidate_id
    finding.updated_at = datetime.now(timezone.utc)
    db.commit()
    return finding


async def hygiene_loop(
    session_factory: Callable[[], Session], run_once: Callable[[], dict[str, Any]],
) -> None:
    if not enabled():
        return
    await asyncio.sleep(START_SECONDS)
    while True:
        try:
            await asyncio.to_thread(run_agent_job, "data_quality", lambda: run_slot(session_factory, run_once))
        except Exception:
            logger.exception("Data hygiene check failed")
        await asyncio.sleep(CHECK_SECONDS)
