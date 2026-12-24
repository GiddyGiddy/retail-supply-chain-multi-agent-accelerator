"""Allow only one open replenishment proposal per SKU and warehouse."""

from datetime import date, datetime, timedelta, timezone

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


def find_open_proposal(
    db: Session, sku: str, warehouse_id: str | None = None, *, exclude: str | None = None,
) -> Approval | None:
    """With no warehouse, any open proposal for the SKU counts, except fixed sandbox tests."""
    approvals = db.scalars(
        select(Approval)
        .options(selectinload(Approval.dispatch))
        .where(Approval.status.in_(("pending", "approved")))
        .order_by(Approval.created_at.desc())
    )
    for approval in approvals:
        payload = approval.payload
        if (
            approval.id != exclude
            and payload.get("sku") == sku
            and (payload.get("warehouse_id") == warehouse_id if warehouse_id is not None
                 else not payload.get("sandbox_test"))
            and (payload.get("reorder_quantity") or 0) > 0
            # A failed run held for review has nothing on order, so it blocks nothing.
            and payload.get("status") != "needs_human_review"
            and _is_open(approval)
        ):
            return approval
    return None


def rejection_signature(payload: dict) -> str | None:
    """What a rejection was about, if it stops applying once that changes: flagged orders or a scenario only."""
    check = (payload.get("demand_check") or {}).get("signature")
    scenario = payload.get("scenario") or {}
    only = scenario.get("signature") if scenario.get("only_scenario") else None
    return f"{check or ''}|{only or ''}" if check or only else None


def recently_rejected(db: Session, sku: str, days: int, signature: str | None = None) -> bool:
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    for approval in db.scalars(select(Approval).where(Approval.status == "rejected")):
        rejected_at = approval.payload.get("rejected_at")
        rejected_for = rejection_signature(approval.payload)
        # A rejection of flagged orders or a scenario stops applying once those change.
        if rejected_for and rejected_for != signature:
            continue
        if (
            approval.payload.get("sku") == sku and not approval.payload.get("sandbox_test")
            and rejected_at and datetime.fromisoformat(rejected_at) > cutoff
        ):
            return True
    return False
