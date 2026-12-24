"""Delete old Business Central snapshots and replenishment run records.

A snapshot is kept while anything still depends on it: the newest one per company, the ones
manifest lines were verified against, and the ones behind pending or approved proposals.
The dispatcher looks the latter up to confirm that a proposal came from the sandbox.
"""

import os
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from src.data_quality.allocation_validation import max_age
from src.models import Approval, BusinessCentralOrderSnapshot, ReplenishmentRun, ShipmentManifestLine

BATCH = 500


def retention() -> timedelta:
    try:
        days = int(os.getenv("SNAPSHOT_RETENTION_DAYS", "7"))
    except ValueError:
        days = 7
    # Never shorter than the age at which a snapshot can still be evaluated.
    return max(timedelta(days=days if 1 <= days <= 365 else 7), max_age())


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _expired_snapshots(db: Session, cutoff: datetime) -> list[str]:
    Snapshot = BusinessCentralOrderSnapshot
    newest: set[tuple[str, str, str]] = set()
    expired = []
    # The documents themselves are not loaded.
    for row in db.execute(
        select(Snapshot.id, Snapshot.tenant_id, Snapshot.environment, Snapshot.company_id, Snapshot.fetched_at)
        .order_by(Snapshot.fetched_at.desc(), Snapshot.id.desc())
    ):
        scope = (row.tenant_id, row.environment, row.company_id)
        if scope in newest and _utc(row.fetched_at) < cutoff:
            expired.append(row.id)
        newest.add(scope)
    if not expired:
        return []
    referenced = set(db.scalars(select(ShipmentManifestLine.bc_snapshot_id).distinct()))
    referenced.update(
        payload.get("planning_snapshot_id")
        for payload in db.scalars(select(Approval.payload).where(Approval.status.in_(("pending", "approved"))))
    )
    return [snapshot_id for snapshot_id in expired if snapshot_id not in referenced]


def purge_expired(db: Session, *, now: datetime | None = None) -> tuple[int, int]:
    """Return how many snapshots and run records were deleted."""
    cutoff = (now or datetime.now(timezone.utc)) - retention()
    snapshots = _expired_snapshots(db, cutoff)
    runs = db.execute(
        select(ReplenishmentRun.slot, ReplenishmentRun.started_at).order_by(ReplenishmentRun.started_at.desc())
    ).all()
    # The dashboard shows the last run, however old it is.
    slots = [run.slot for run in runs[1:] if _utc(run.started_at) < cutoff]
    for start in range(0, len(snapshots), BATCH):
        db.execute(delete(BusinessCentralOrderSnapshot).where(
            BusinessCentralOrderSnapshot.id.in_(snapshots[start:start + BATCH])
        ))
    for start in range(0, len(slots), BATCH):
        db.execute(delete(ReplenishmentRun).where(ReplenishmentRun.slot.in_(slots[start:start + BATCH])))
    db.commit()
    return len(snapshots), len(slots)
