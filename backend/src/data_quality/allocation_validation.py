"""Deterministic checks that decide whether a manifest row may be marked verified.

"Verified" means the submitter's claim is consistent with the saved Business Central
snapshot and resolves to exactly one tracked shipment. It does not mean the goods were
physically loaded. Anything that fails or cannot be checked stays unverified, with
reason codes. No quantities are converted and no values are guessed.
"""

import json
import os
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.data_quality.manifests import ManifestScope, current_manifests
from src.models import BusinessCentralOrderSnapshot, ShipmentManifest, ShipmentManifestLine

DEFAULT_MAX_AGE_HOURS = 24


def _key(value: Any) -> str:
    return re.sub(r"\s+", "", value).upper() if isinstance(value, str) else ""


def max_age() -> timedelta:
    try:
        hours = int(os.getenv("ALLOCATION_MAX_AGE_HOURS", str(DEFAULT_MAX_AGE_HOURS)))
    except ValueError:
        hours = DEFAULT_MAX_AGE_HOURS
    return timedelta(hours=hours if 1 <= hours <= 168 else DEFAULT_MAX_AGE_HOURS)


def unit_aliases() -> dict[str, str]:
    """Explicit manifest-unit to BC-unit-code equivalences from ALLOCATION_UOM_ALIASES (JSON object)."""
    try:
        raw = json.loads(os.getenv("ALLOCATION_UOM_ALIASES", "") or "{}")
    except ValueError:
        return {}
    if not isinstance(raw, dict):
        return {}
    return {_key(k): _key(v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _decimal(value: Any) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def latest_snapshot(db: Session, scope: ManifestScope) -> BusinessCentralOrderSnapshot | None:
    return db.scalar(
        select(BusinessCentralOrderSnapshot)
        .where(
            BusinessCentralOrderSnapshot.tenant_id == scope.tenant_id,
            BusinessCentralOrderSnapshot.environment == scope.environment,
            BusinessCentralOrderSnapshot.company_id == scope.company_id,
        )
        .order_by(BusinessCentralOrderSnapshot.fetched_at.desc(), BusinessCentralOrderSnapshot.id.desc())
        .limit(1)
    )


def _index(snapshot: BusinessCentralOrderSnapshot | None) -> dict[tuple[str, int], tuple[dict, dict]]:
    """Map (PO number, line number) to (order, line); ambiguous keys are dropped."""
    found: dict[tuple[str, int], list[tuple[dict, dict]]] = {}
    if snapshot is None or not isinstance(snapshot.snapshot, dict):
        return {}
    for order in snapshot.snapshot.get("orders", []):
        for line in order.get("lines", []):
            sequence = line.get("sequence")
            if isinstance(sequence, int) and not isinstance(sequence, bool):
                found.setdefault((_key(order.get("number")), sequence), []).append((order, line))
    return {key: pairs[0] for key, pairs in found.items() if len(pairs) == 1}


def _check(
    line: ShipmentManifestLine, *, now: datetime, age: timedelta, snapshot_ok: bool, bc: tuple[dict, dict] | None,
    total: Decimal, aliases: dict[str, str],
) -> list[str]:
    reasons: list[str] = []
    if line.resolution_status != "resolved" or not line.shipment_reference:
        reasons.append("shipment_unresolved")
    else:
        resolved = _aware(line.resolved_at)
        if resolved is None or now - resolved > age:
            reasons.append("resolution_stale")
    if not snapshot_ok:
        reasons.append("bc_snapshot_unavailable_or_stale")
        return reasons
    if bc is None:
        reasons.append("po_line_not_found")
        return reasons
    _, bc_line = bc
    if _key(bc_line.get("item_number")) != _key(line.item_sku):
        reasons.append("item_mismatch")
    bc_unit = _key(bc_line.get("unit_of_measure"))
    manifest_unit = _key(line.uom)
    if not bc_unit:
        reasons.append("unit_unknown")
    elif bc_unit != manifest_unit and aliases.get(manifest_unit) != bc_unit:
        reasons.append("unit_mismatch")
    ordered, received = _decimal(bc_line.get("quantity")), _decimal(bc_line.get("received_quantity"))
    if ordered is None or received is None:
        reasons.append("bc_quantity_invalid")
    else:
        if total > ordered:
            reasons.append("over_allocated")
        if received >= ordered:
            reasons.append("line_fully_received")
    return reasons


def validate_allocations(db: Session, scope: ManifestScope, *, now: datetime | None = None) -> dict:
    """Re-evaluate every manifest row in scope against the latest saved BC snapshot."""
    now = now or datetime.now(timezone.utc)
    age, aliases = max_age(), unit_aliases()
    snapshot = latest_snapshot(db, scope)
    fetched = _aware(snapshot.fetched_at) if snapshot else None
    snapshot_ok = snapshot is not None and fetched is not None and now - fetched <= age
    index = _index(snapshot)
    current = [manifest for manifest, _ in current_manifests(db, scope) if manifest.status == "active"]
    current_ids = {manifest.id for manifest in current}
    lines = [line for manifest in current for line in manifest.lines]
    totals: Counter = Counter()
    for line in lines:
        totals[(_key(line.po_number), line.po_line_no)] += line.allocated_qty
    counts: Counter = Counter()
    for line in lines:
        position = (_key(line.po_number), line.po_line_no)
        bc = index.get(position)
        reasons = _check(
            line, now=now, age=age, snapshot_ok=snapshot_ok, bc=bc, total=totals[position], aliases=aliases,
        )
        line.status = "unverified" if reasons else "verified"
        line.validation_reasons = sorted(set(reasons))
        line.validated_at, line.bc_snapshot_id = now, snapshot.id if snapshot else None
        line.bc_purchase_order_id = str(bc[0].get("id")) if bc else None
        line.bc_purchase_order_line_id = str(bc[1].get("id")) if bc else None
        counts[line.status] += 1
    for stale in db.scalars(
        select(ShipmentManifestLine).join(ShipmentManifest).where(
            ShipmentManifest.tenant_id == scope.tenant_id, ShipmentManifest.environment == scope.environment,
            ShipmentManifest.company_id == scope.company_id, ShipmentManifest.id.not_in(current_ids or {""}),
            ShipmentManifestLine.status == "verified",
        )
    ):
        stale.status, stale.validation_reasons = "unverified", ["manifest_not_current"]
    db.commit()
    reason_counts = Counter(reason for line in lines for reason in line.validation_reasons or [])
    return {
        "snapshot_id": snapshot.id if snapshot else None, "snapshot_fetched_at": fetched,
        "manifests": len(current), "lines": len(lines),
        "by_status": dict(counts), "by_reason": dict(reason_counts),
    }
