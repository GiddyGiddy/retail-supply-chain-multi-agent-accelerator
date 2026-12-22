from datetime import datetime, timedelta, timezone

from sqlalchemy import select

import test_allocation_validation as allocation_tests
from src.models import (
    Approval, BusinessCentralOrderSnapshot, ReplenishmentRun, ShipmentManifest, ShipmentManifestLine,
)
from src.retention import purge_expired

api = allocation_tests.api
NOW = datetime(2026, 12, 20, tzinfo=timezone.utc)


def _snapshot(name, days_old, environment="Sandbox"):
    return BusinessCentralOrderSnapshot(
        id=name, tenant_id="t", environment=environment, company_id="c",
        fetched_at=NOW - timedelta(days=days_old), snapshot={},
    )


def _approval(status, snapshot_id):
    return Approval(title="t", summary="s", status=status, payload={"planning_snapshot_id": snapshot_id})


def _run(slot, days_old):
    return ReplenishmentRun(slot=slot, status="complete", started_at=NOW - timedelta(days=days_old))


def _remaining(db):
    return set(db.scalars(select(BusinessCentralOrderSnapshot.id))), set(db.scalars(select(ReplenishmentRun.slot)))


def test_only_snapshots_that_nothing_depends_on_are_deleted(api, monkeypatch):
    monkeypatch.delenv("SNAPSHOT_RETENTION_DAYS", raising=False)
    _, sessions = api
    with sessions() as db:
        manifest = ShipmentManifest(
            tenant_id="t", environment="Sandbox", company_id="c", source_type="supplier_asn", source_name="V",
            manifest_id="M", revision=1, status="cancelled", content_sha256="0" * 64, submitted_by="u",
        )
        manifest.lines.append(ShipmentManifestLine(
            source_allocation_id="A", po_number="PO", po_line_no=1, item_sku="S", allocated_qty=1, uom="PCS",
            transport_mode="sea", carrier_code="X", tracker_provider="Y", bc_snapshot_id="verified",
        ))
        db.add_all([
            manifest,
            _snapshot("newest", 30), _snapshot("pending", 40), _snapshot("approved", 41),
            _snapshot("verified", 42), _snapshot("rejected", 43), _snapshot("superseded", 44),
            _snapshot("unused", 45), _snapshot("other-company-only", 90, environment="Other"),
            _approval("pending", "pending"), _approval("approved", "approved"),
            _approval("rejected", "rejected"), _approval("superseded", "superseded"),
            _run("new", 1), _run("old", 30),
        ])
        db.commit()

        assert purge_expired(db, now=NOW) == (3, 1)

        snapshots, slots = _remaining(db)
        assert snapshots == {"newest", "pending", "approved", "verified", "other-company-only"}
        assert slots == {"new"}


def test_recent_data_and_the_last_run_are_kept(api, monkeypatch):
    _, sessions = api
    # Retention cannot be set below the age at which a snapshot is still usable.
    monkeypatch.setenv("SNAPSHOT_RETENTION_DAYS", "1")
    monkeypatch.setenv("ALLOCATION_MAX_AGE_HOURS", "72")
    with sessions() as db:
        db.add_all([_snapshot("newest", 0), _snapshot("still-usable", 2), _run("only", 30)])
        db.commit()

        assert purge_expired(db, now=NOW) == (0, 0)
