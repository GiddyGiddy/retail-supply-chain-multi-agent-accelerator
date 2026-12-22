"""Allow only one open replenishment proposal per SKU and warehouse."""

from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from src.models import Approval

_UNCERTAIN_DISPATCH = {"in_progress", "needs_review", "recovery_in_progress"}


def lock_item_location(db: Session, sku: str, warehouse_id: str) -> None:
    """Serialise check-then-insert across API replicas until the transaction ends."""
    if db.get_bind().dialect.name == "postgresql":
        db.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"proposal:{sku}:{warehouse_id}"))))


def _expected_arrival(approval: Approval) -> date | None:
    requested = (approval.payload.get("po_draft") or {}).get("requested_delivery_date")
    if requested:
        return date.fromisoformat(requested)
    selected = (approval.payload.get("sourcing_analysis") or {}).get("selected") or {}
    lead_days = selected.get("lead_time_days")
    return None if lead_days is None else approval.created_at.date() + timedelta(days=int(lead_days))


def _is_open(approval: Approval) -> bool:
    if approval.status == "pending":
        return True
    if approval.dispatch is not None and approval.dispatch.status in _UNCERTAIN_DISPATCH:
        return True
    # Approved stock stays on its way until the expected arrival date.
    arrival = _expected_arrival(approval)
    return arrival is not None and arrival >= date.today()


def find_open_proposal(db: Session, sku: str, warehouse_id: str) -> Approval | None:
    approvals = db.scalars(
        select(Approval)
        .options(selectinload(Approval.dispatch))
        .where(Approval.status.in_(("pending", "approved")))
        .order_by(Approval.created_at.desc())
    )
    for approval in approvals:
        payload = approval.payload
        if (
            payload.get("sku") == sku
            and payload.get("warehouse_id") == warehouse_id
            and (payload.get("reorder_quantity") or 0) > 0
            # A failed run held for review has nothing on order, so it blocks nothing.
            and payload.get("status") != "needs_human_review"
            and _is_open(approval)
        ):
            return approval
    return None
