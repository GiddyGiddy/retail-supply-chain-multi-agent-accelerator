from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import (
    JSON, CheckConstraint, DateTime, ForeignKey, Index, Integer, Numeric, String, Text, UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from src.database import Base


class Approval(Base):
    __tablename__ = "approvals"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    dispatch: Mapped["PurchaseOrderDispatch | None"] = relationship(
        back_populates="approval", uselist=False
    )
    confirmations: Mapped[list["VendorConfirmationCheck"]] = relationship(
        order_by="VendorConfirmationCheck.checked_at"
    )

    @property
    def confirmation(self) -> "VendorConfirmationCheck | None":
        """The latest check of a supplier's confirmation."""
        return self.confirmations[-1] if self.confirmations else None


class DecisionCard(Base):
    """A choice a planner has to make about a delay-caused shortage, and what was chosen."""

    __tablename__ = "decision_cards"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    item_number: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    # open, decided, withdrawn (shortage gone), expired (data too old), closed (decided, then gone)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="open")
    content: Mapped[dict] = mapped_column(JSON, nullable=False)
    version: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    choice: Mapped[str | None] = mapped_column(String(20), nullable=True)
    decision: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approval_id: Mapped[str | None] = mapped_column(ForeignKey("approvals.id"), nullable=True)


class ExceptionCase(Base):
    """A complex exception, the strategist's ranked options for it and what a person chose."""

    __tablename__ = "exception_cases"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    # One exception keeps its key across runs, e.g. "delay:SKU-1".
    key: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(30), nullable=False)
    item_number: Mapped[str] = mapped_column(String(100), nullable=False)
    # queued, analyzing, open, decided, withdrawn (gone), expired (too old)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="queued", index=True)
    trigger: Mapped[dict] = mapped_column(JSON, nullable=False)
    signature: Mapped[str] = mapped_column(String(64), nullable=False)
    facts: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    options: Mapped[list | None] = mapped_column(JSON, nullable=True)
    analysis: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    choice: Mapped[str | None] = mapped_column(String(1), nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approval_id: Mapped[str | None] = mapped_column(ForeignKey("approvals.id"), nullable=True)


class HygieneRun(Base):
    """One scheduled watchdog pass per time slot, so replicas and restarts do not repeat it."""

    __tablename__ = "hygiene_runs"

    slot: Mapped[str] = mapped_column(String(16), primary_key=True)
    report: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class HygieneFinding(Base):
    """A data problem the watchdog found, its candidate fixes and what a person did about it."""

    __tablename__ = "hygiene_findings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    key: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    # stale_draft, unit_mismatch, carrier_unmapped, stuck_operation
    kind: Mapped[str] = mapped_column(String(30), nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    severity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # open, dismissed, resolved (no longer found, or fixed here)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="open", index=True)
    evidence: Mapped[dict] = mapped_column(JSON, nullable=False)
    candidates: Mapped[list] = mapped_column(JSON, nullable=False)
    choice: Mapped[str] = mapped_column(String(60), nullable=False)
    explanation: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[str] = mapped_column(String(10), nullable=False, default="rules")
    signature: Mapped[str] = mapped_column(String(64), nullable=False)
    snooze_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )


class NegotiationCase(Base):
    """A supplier's emailed reply about a draft order, the counter-offers for it and what was done."""

    __tablename__ = "negotiation_cases"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    approval_id: Mapped[str] = mapped_column(ForeignKey("approvals.id"), nullable=False, index=True)
    message_id: Mapped[str] = mapped_column(String(500), nullable=False, unique=True)
    # Replies about the same order are numbered; a newer one replaces the older options.
    round: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # received, analyzing, awaiting_approval, needs_review, executing, executed, dismissed, superseded
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="received", index=True)
    po_number: Mapped[str] = mapped_column(String(40), nullable=False)
    sender: Mapped[str] = mapped_column(String(320), nullable=False)
    vendor_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    subject: Mapped[str] = mapped_column(String(300), nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Removed once the case is closed.
    body: Mapped[str | None] = mapped_column(Text, nullable=True)
    baseline: Mapped[list | None] = mapped_column(JSON, nullable=True)
    offer: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    simulation: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    options: Mapped[list | None] = mapped_column(JSON, nullable=True)
    recommendation: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    executed_option: Mapped[str | None] = mapped_column(String(1), nullable=True)
    executed_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    execution: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )


class PolicyObservation(Base):
    """One approver action on a proposal: a rejection, or what became of its draft in Business Central."""

    __tablename__ = "policy_observations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    approval_id: Mapped[str] = mapped_column(ForeignKey("approvals.id"), nullable=False, unique=True)
    # watching (draft not released yet), queued, analyzing, learned
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="queued", index=True)
    # pending, rejected, edited, released_unchanged, deleted, unknown
    outcome: Mapped[str] = mapped_column(String(30), nullable=False)
    proposed: Mapped[dict] = mapped_column(JSON, nullable=False)
    # The draft as Business Central created it; it may set its own dates.
    baseline: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    final: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    changes: Mapped[list | None] = mapped_column(JSON, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    root_cause: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )


class PolicyLesson(Base):
    """An operational lesson from approver actions. Context for later runs; it changes no master data."""

    __tablename__ = "policy_lessons"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    key: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    category: Mapped[str] = mapped_column(String(30), nullable=False)
    item_number: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    vendor_id: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    quarter: Mapped[int | None] = mapped_column(Integer, nullable=True)
    statement: Mapped[str] = mapped_column(Text, nullable=False, default="")
    evidence: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    contrary: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    retracted_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )


class VendorConfirmationCheck(Base):
    """What a supplier confirmed compared with the draft order. The pasted text is not stored."""

    __tablename__ = "vendor_confirmation_checks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    approval_id: Mapped[str] = mapped_column(ForeignKey("approvals.id"), nullable=False, index=True)
    checked_by: Mapped[str] = mapped_column(String(255), nullable=False)
    checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    result: Mapped[dict] = mapped_column(JSON, nullable=False)


class ExternalContextRun(Base):
    __tablename__ = "external_context_runs"

    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ExternalContextLiveRun(Base):
    """One collection attempt per time slot for free, frequently refreshed sources."""

    __tablename__ = "external_context_live_runs"

    slot: Mapped[str] = mapped_column(String(16), primary_key=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ReplenishmentRun(Base):
    """One scheduled replenishment attempt per time slot, with its per-item outcome."""

    __tablename__ = "replenishment_runs"

    slot: Mapped[str] = mapped_column(String(16), primary_key=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    report: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ModelAnswer(Base):
    """What the model said about one set of facts, so it is asked only once."""

    __tablename__ = "model_answers"

    signature: Mapped[str] = mapped_column(String(64), primary_key=True)
    answers: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )


class ExternalContextReport(Base):
    __tablename__ = "external_context_reports"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    source: Mapped[str] = mapped_column(String(200), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    approved_by: Mapped[str] = mapped_column(String(255), nullable=False)
    result: Mapped[dict] = mapped_column(JSON, nullable=False)


class BusinessCentralOrderSnapshot(Base):
    __tablename__ = "business_central_order_snapshots"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    tenant_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    environment: Mapped[str] = mapped_column(String(40), nullable=False)
    company_id: Mapped[str] = mapped_column(String(36), nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    snapshot: Mapped[dict] = mapped_column(JSON, nullable=False)


class ShipmentAllocationCandidateRecord(Base):
    __tablename__ = "shipment_allocation_candidates"
    __table_args__ = (
        CheckConstraint("status = 'unverified'", name="ck_allocation_candidate_unverified"),
        CheckConstraint("allocated_quantity > 0", name="ck_allocation_candidate_positive_quantity"),
        CheckConstraint("expires_at > observed_at", name="ck_allocation_candidate_evidence_period"),
        Index("ix_allocation_candidate_line", "tenant_id", "environment", "company_id", "purchase_order_line_id"),
        Index("ix_allocation_candidate_shipment", "tenant_id", "environment", "company_id", "shipment_provider", "shipment_reference"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    tenant_id: Mapped[str] = mapped_column(String(36), nullable=False)
    environment: Mapped[str] = mapped_column(String(40), nullable=False)
    company_id: Mapped[str] = mapped_column(String(36), nullable=False)
    purchase_order_id: Mapped[str] = mapped_column(String(36), nullable=False)
    purchase_order_line_id: Mapped[str] = mapped_column(String(36), nullable=False)
    shipment_provider: Mapped[str] = mapped_column(String(20), nullable=False)
    shipment_reference: Mapped[str] = mapped_column(String(100), nullable=False)
    container_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    item_number: Mapped[str] = mapped_column(String(100), nullable=False)
    allocated_quantity: Mapped[Decimal] = mapped_column(Numeric(38, 12), nullable=False)
    unit_of_measure: Mapped[str] = mapped_column(String(30), nullable=False)
    evidence_source: Mapped[str] = mapped_column(String(200), nullable=False)
    evidence_reference: Mapped[str] = mapped_column(String(500), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="unverified")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )


class ShipmentManifest(Base):
    """One submitted revision of a manifest. A later revision replaces the whole earlier one."""

    __tablename__ = "shipment_manifests"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "environment", "company_id", "source_name", "manifest_id", "revision",
            name="uq_shipment_manifest_revision",
        ),
        CheckConstraint("status in ('active', 'cancelled')", name="ck_shipment_manifest_status"),
        CheckConstraint("revision >= 1", name="ck_shipment_manifest_revision"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    tenant_id: Mapped[str] = mapped_column(String(36), nullable=False)
    environment: Mapped[str] = mapped_column(String(40), nullable=False)
    company_id: Mapped[str] = mapped_column(String(36), nullable=False)
    source_type: Mapped[str] = mapped_column(String(20), nullable=False)
    source_name: Mapped[str] = mapped_column(String(100), nullable=False)
    manifest_id: Mapped[str] = mapped_column(String(100), nullable=False)
    supplier_code: Mapped[str | None] = mapped_column(String(50), nullable=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    submitted_by: Mapped[str] = mapped_column(String(255), nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    lines: Mapped[list["ShipmentManifestLine"]] = relationship(
        back_populates="manifest", cascade="all, delete-orphan"
    )


class ShipmentManifestLine(Base):
    """A submitter's claim about one allocation. It stays unverified until later checks pass."""

    __tablename__ = "shipment_manifest_lines"
    __table_args__ = (
        UniqueConstraint("manifest_pk", "source_allocation_id", name="uq_manifest_line_identity"),
        CheckConstraint("allocated_qty > 0", name="ck_manifest_line_positive_quantity"),
        CheckConstraint(
            "resolution_status in ('pending', 'resolved', 'unresolved', 'ambiguous', 'error')",
            name="ck_manifest_line_resolution_status",
        ),
        CheckConstraint("status in ('unverified', 'verified')", name="ck_manifest_line_status"),
        Index("ix_manifest_line_po", "po_number", "po_line_no"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    manifest_pk: Mapped[str] = mapped_column(ForeignKey("shipment_manifests.id"), nullable=False)
    source_allocation_id: Mapped[str] = mapped_column(String(100), nullable=False)
    po_number: Mapped[str] = mapped_column(String(20), nullable=False)
    po_line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    item_sku: Mapped[str] = mapped_column(String(50), nullable=False)
    gtin: Mapped[str | None] = mapped_column(String(14), nullable=True)
    allocated_qty: Mapped[Decimal] = mapped_column(Numeric(38, 12), nullable=False)
    uom: Mapped[str] = mapped_column(String(10), nullable=False)
    transport_mode: Mapped[str] = mapped_column(String(10), nullable=False)
    carrier_code: Mapped[str] = mapped_column(String(20), nullable=False)
    tracker_provider: Mapped[str] = mapped_column(String(20), nullable=False)
    master_bol: Mapped[str | None] = mapped_column(String(50), nullable=True)
    tracking_number: Mapped[str | None] = mapped_column(String(50), nullable=True)
    container_number: Mapped[str | None] = mapped_column(String(50), nullable=True)
    sscc: Mapped[str | None] = mapped_column(String(50), nullable=True)
    etd: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="unverified")
    shipment_reference: Mapped[str | None] = mapped_column(String(100), nullable=True)
    resolution_status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    resolution_reason: Mapped[str | None] = mapped_column(String(40), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    validation_reasons: Mapped[list | None] = mapped_column(JSON, nullable=True)
    validated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    bc_snapshot_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    bc_purchase_order_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    bc_purchase_order_line_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    manifest: Mapped[ShipmentManifest] = relationship(back_populates="lines")


class PurchaseOrderDispatch(Base):
    __tablename__ = "purchase_order_dispatches"

    approval_id: Mapped[str] = mapped_column(ForeignKey("approvals.id"), primary_key=True)
    reference: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="held")
    approved_by: Mapped[str] = mapped_column(String(255), nullable=False)
    approved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    approved_payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    approval: Mapped[Approval] = relationship(back_populates="dispatch")
    attempt: Mapped["PurchaseOrderDispatchAttempt | None"] = relationship(
        back_populates="dispatch", uselist=False
    )
    reconciliations: Mapped[list["PurchaseOrderDispatchReconciliation"]] = relationship(
        back_populates="dispatch", order_by="PurchaseOrderDispatchReconciliation.reconciled_at"
    )
    recovery: Mapped["PurchaseOrderDraftRecovery | None"] = relationship(
        back_populates="dispatch", uselist=False
    )


class PurchaseOrderDispatchAttempt(Base):
    __tablename__ = "purchase_order_dispatch_attempts"

    approval_id: Mapped[str] = mapped_column(
        ForeignKey("purchase_order_dispatches.approval_id"), primary_key=True
    )
    started_by: Mapped[str] = mapped_column(String(255), nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    erp_order_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    erp_order_number: Mapped[str | None] = mapped_column(String(100), nullable=True)
    outcome: Mapped[str] = mapped_column(String(30), nullable=False, default="in_progress")
    dispatch: Mapped[PurchaseOrderDispatch] = relationship(back_populates="attempt")


class PurchaseOrderDispatchReconciliation(Base):
    __tablename__ = "purchase_order_dispatch_reconciliations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    approval_id: Mapped[str] = mapped_column(ForeignKey("purchase_order_dispatches.approval_id"), nullable=False)
    started_by: Mapped[str] = mapped_column(String(255), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    outcome: Mapped[str] = mapped_column(String(30), nullable=False)
    erp_order_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    erp_order_number: Mapped[str | None] = mapped_column(String(100), nullable=True)
    reconciled_by: Mapped[str] = mapped_column(String(255), nullable=False)
    reconciled_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    evidence: Mapped[str] = mapped_column(Text, nullable=False)
    dispatch: Mapped[PurchaseOrderDispatch] = relationship(back_populates="reconciliations")


class PurchaseOrderDraftRecovery(Base):
    __tablename__ = "purchase_order_draft_recoveries"

    approval_id: Mapped[str] = mapped_column(ForeignKey("purchase_order_dispatches.approval_id"), primary_key=True)
    erp_order_id: Mapped[str] = mapped_column(String(100), nullable=False)
    started_by: Mapped[str] = mapped_column(String(255), nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    outcome: Mapped[str] = mapped_column(String(30), nullable=False, default="in_progress")
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dispatch: Mapped[PurchaseOrderDispatch] = relationship(back_populates="recovery")
