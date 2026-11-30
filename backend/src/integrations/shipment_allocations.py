"""Persistence for unverified shipment allocation candidates."""

from sqlalchemy.orm import Session

from agents.external_context.shipment_mapping import ShipmentAllocationCandidate
from src.models import ShipmentAllocationCandidateRecord


def stage_candidate(db: Session, candidate: ShipmentAllocationCandidate) -> ShipmentAllocationCandidateRecord:
    candidate = ShipmentAllocationCandidate.model_validate(candidate.model_dump())
    record = ShipmentAllocationCandidateRecord(
        tenant_id=str(candidate.tenant_id),
        environment=candidate.environment,
        company_id=str(candidate.company_id),
        purchase_order_id=str(candidate.purchase_order_id),
        purchase_order_line_id=str(candidate.purchase_order_line_id),
        shipment_provider=candidate.shipment_provider,
        shipment_reference=candidate.shipment_reference,
        container_id=candidate.container_id,
        item_number=candidate.item_number,
        allocated_quantity=candidate.allocated_quantity,
        unit_of_measure=candidate.unit_of_measure,
        evidence_source=candidate.evidence_source,
        evidence_reference=candidate.evidence_reference,
        observed_at=candidate.observed_at,
        expires_at=candidate.expires_at,
        status=candidate.status,
    )
    db.add(record)
    return record
