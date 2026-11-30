from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, Index, Numeric, String, Text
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
