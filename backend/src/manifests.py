"""Store submitted shipment manifests under explicit revision rules.

A later revision replaces the whole earlier manifest. A cancelled manifest stays
cancelled. Rows are stored as unverified claims; resolution only records which
provider shipment a row's keys point to and never marks a row verified.
"""

import os
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Protocol
from uuid import UUID

from sqlalchemy import and_, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from agents.external_context.manifest import ManifestSubmission, content_hash, normalize
from agents.external_context.resolvers import Resolution, norm_key
from src.models import ShipmentManifest, ShipmentManifestLine

MAX_LOOKUPS = 50


class ManifestConfigError(RuntimeError):
    """The BC company the manifests belong to is not configured."""


class ManifestConflict(RuntimeError):
    """The submission contradicts what is already stored."""


class ManifestNotFound(RuntimeError):
    """No such manifest in the configured BC company."""


class Resolves(Protocol):
    def resolve(self, provider: str, key: str, carrier_code: str) -> Resolution: ...


@dataclass(frozen=True)
class ManifestScope:
    tenant_id: str
    environment: str
    company_id: str


def manifest_scope_from_env() -> ManifestScope:
    environment = os.getenv("BC_ENVIRONMENT", "")
    try:
        tenant, company = UUID(os.getenv("BC_TENANT_ID", "")), UUID(os.getenv("BC_COMPANY_ID", ""))
    except ValueError as error:
        raise ManifestConfigError("The Business Central tenant and company are not configured") from error
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", environment):
        raise ManifestConfigError("The Business Central environment is not configured")
    return ManifestScope(str(tenant), environment, str(company))


def _scope_filter(scope: ManifestScope) -> list:
    return [
        ShipmentManifest.tenant_id == scope.tenant_id, ShipmentManifest.environment == scope.environment,
        ShipmentManifest.company_id == scope.company_id,
    ]


def submit_manifest(
    db: Session, scope: ManifestScope, submission: ManifestSubmission, submitted_by: str,
) -> tuple[ShipmentManifest, bool]:
    """Return the stored manifest and whether it was newly created. Raises ValueError on bad content."""
    manifest_id, supplier_code, lines = normalize(submission)
    digest = content_hash(submission, lines)
    latest = db.scalar(
        select(ShipmentManifest)
        .where(*_scope_filter(scope), ShipmentManifest.source_name == submission.source_name,
               ShipmentManifest.manifest_id == manifest_id)
        .order_by(ShipmentManifest.revision.desc()).limit(1)
    )
    if latest is not None:
        if submission.revision == latest.revision:
            if latest.content_sha256 == digest:
                return latest, False
            raise ManifestConflict("This revision already exists with different content")
        if submission.revision < latest.revision:
            raise ManifestConflict("A newer revision of this manifest already exists")
        if latest.status == "cancelled":
            raise ManifestConflict("This manifest was cancelled and cannot be revised")
    manifest = ShipmentManifest(
        tenant_id=scope.tenant_id, environment=scope.environment, company_id=scope.company_id,
        source_type=submission.source_type, source_name=submission.source_name, manifest_id=manifest_id,
        supplier_code=supplier_code, revision=submission.revision, status=submission.status,
        content_sha256=digest, submitted_by=submitted_by, sent_at=submission.sent_at,
        lines=[
            ShipmentManifestLine(
                source_allocation_id=line.source_allocation_id, po_number=line.po_number,
                po_line_no=line.po_line_no, item_sku=line.item_sku, gtin=line.gtin,
                allocated_qty=line.allocated_qty, uom=line.uom, transport_mode=line.transport_mode,
                carrier_code=line.carrier_code, tracker_provider=line.tracker_provider,
                master_bol=line.master_bol, tracking_number=line.tracking_number,
                container_number=line.container_number, sscc=line.sscc, etd=line.etd,
            )
            for line in lines
        ],
    )
    db.add(manifest)
    if latest is not None:
        # An older revision's rows must never stay verified once a newer revision exists.
        for old in db.scalars(
            select(ShipmentManifestLine).join(ShipmentManifest).where(
                *_scope_filter(scope), ShipmentManifest.source_name == submission.source_name,
                ShipmentManifest.manifest_id == manifest_id, ShipmentManifestLine.status == "verified",
            )
        ):
            old.status, old.validation_reasons = "unverified", ["manifest_not_current"]
    try:
        db.commit()
    except IntegrityError as error:
        db.rollback()
        raise ManifestConflict("The manifest was changed by a concurrent submission") from error
    return manifest, True


def _find(db: Session, scope: ManifestScope, manifest_pk: str) -> ShipmentManifest:
    manifest = db.scalar(select(ShipmentManifest).where(ShipmentManifest.id == manifest_pk, *_scope_filter(scope)))
    if manifest is None:
        raise ManifestNotFound("Manifest not found")
    return manifest


def manifest_lines(db: Session, scope: ManifestScope, manifest_pk: str) -> list[ShipmentManifestLine]:
    manifest = _find(db, scope, manifest_pk)
    return sorted(manifest.lines, key=lambda line: (line.po_number, line.po_line_no, line.source_allocation_id))


def is_closed(line: ShipmentManifestLine) -> bool:
    """Business Central no longer shows the PO line as open, so its shipment needs no more calls."""
    return bool({"line_fully_received", "po_line_not_found"} & set(line.validation_reasons or []))


def resolve_manifest(
    db: Session, scope: ManifestScope, manifest_pk: str, resolver: Resolves, *,
    only: Callable[[ShipmentManifestLine], bool] | None = None,
) -> dict:
    """Look up each distinct shipment key once and record the outcome on its rows."""
    manifest = _find(db, scope, manifest_pk)
    newest = db.scalar(
        select(func.max(ShipmentManifest.revision)).where(
            *_scope_filter(scope), ShipmentManifest.source_name == manifest.source_name,
            ShipmentManifest.manifest_id == manifest.manifest_id,
        )
    )
    if manifest.revision != newest or manifest.status != "active":
        raise ManifestConflict("Only the latest active revision of a manifest can be resolved")
    groups: dict[tuple[str, str, str], list[ShipmentManifestLine]] = {}
    for line in manifest.lines:
        if only is not None and not only(line):
            continue
        key = line.master_bol if line.tracker_provider == "terminal49" else line.tracking_number
        groups.setdefault((line.tracker_provider, line.carrier_code, str(key)), []).append(line)
    if len(groups) > MAX_LOOKUPS:
        raise ValueError(f"A manifest may require at most {MAX_LOOKUPS} shipment lookups")
    now = datetime.now(timezone.utc)
    for (provider, carrier, key), group in groups.items():
        result = resolver.resolve(provider, key, carrier)
        for line in group:
            status, reason, reference = result.status, result.reason, result.reference
            if provider == "terminal49" and status == "resolved" and norm_key(line.container_number) not in result.containers:
                status, reason, reference = "unresolved", "container_not_on_shipment", None
            if status == "error" and line.resolution_status == "resolved" and line.shipment_reference:
                # A failed call says nothing new about the shipment. The earlier result still
                # expires on time, because its resolved_at is left unchanged.
                line.resolution_reason = reason
                continue
            line.resolution_status, line.resolution_reason = status, reason
            line.shipment_reference, line.resolved_at = reference, now
            # A changed resolution invalidates any earlier verification until it is checked again.
            line.status, line.validation_reasons = "unverified", ["revalidation_required"]
    db.commit()
    return {
        "manifest_id": manifest.manifest_id, "revision": manifest.revision, "lookups": len(groups),
        "lines": len(manifest.lines),
        "by_status": dict(Counter(line.resolution_status for line in manifest.lines)),
        "by_reason": dict(Counter(line.resolution_reason for line in manifest.lines)),
    }


def refresh_expiring_resolutions(
    db: Session, scope: ManifestScope, resolver: Resolves, *, older_than: timedelta, now: datetime | None = None,
) -> int:
    """Repeat earlier successful lookups before they expire, oldest first. Returns the lookups made."""
    cutoff = (now or datetime.now(timezone.utc)) - older_than

    def resolved_at(line: ShipmentManifestLine) -> datetime:
        value = line.resolved_at
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

    def due(line: ShipmentManifestLine) -> bool:
        return (
            line.resolution_status == "resolved" and line.resolved_at is not None
            and resolved_at(line) <= cutoff and not is_closed(line)
        )

    pending = []
    for manifest, _ in current_manifests(db, scope):
        lines = [line for line in manifest.lines if due(line)] if manifest.status == "active" else []
        if lines:
            pending.append((min(map(resolved_at, lines)), manifest.id))
    lookups = 0
    for _, manifest_pk in sorted(pending):
        if lookups >= MAX_LOOKUPS:
            break
        try:
            lookups += resolve_manifest(db, scope, manifest_pk, resolver, only=due)["lookups"]
        except (ManifestConflict, ValueError):
            # Revised or cancelled meanwhile, or too many shipments for one pass.
            db.rollback()
    return lookups


def current_manifests(db: Session, scope: ManifestScope) -> list[tuple[ShipmentManifest, int]]:
    """The latest revision of each manifest with its line count."""
    newest = (
        select(
            ShipmentManifest.source_name, ShipmentManifest.manifest_id,
            func.max(ShipmentManifest.revision).label("revision"),
        )
        .where(*_scope_filter(scope))
        .group_by(ShipmentManifest.source_name, ShipmentManifest.manifest_id)
        .subquery()
    )
    manifests = list(db.scalars(
        select(ShipmentManifest)
        .join(newest, and_(
            ShipmentManifest.source_name == newest.c.source_name,
            ShipmentManifest.manifest_id == newest.c.manifest_id,
            ShipmentManifest.revision == newest.c.revision,
        ))
        .where(*_scope_filter(scope))
        .order_by(ShipmentManifest.received_at.desc())
    ))
    counts = dict(db.execute(
        select(ShipmentManifestLine.manifest_pk, func.count())
        .where(ShipmentManifestLine.manifest_pk.in_([manifest.id for manifest in manifests]))
        .group_by(ShipmentManifestLine.manifest_pk)
    ).all()) if manifests else {}
    return [(manifest, counts.get(manifest.id, 0)) for manifest in manifests]
