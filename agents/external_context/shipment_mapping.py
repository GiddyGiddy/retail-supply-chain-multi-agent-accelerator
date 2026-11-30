"""Shipment mapping contracts and safeguards for an unavailable allocation source."""

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal, Mapping
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from agents.external_context.shipment_providers import SHIPMENT_PROVIDERS, normalize_reference

MAPPING_UNAVAILABLE = "No authoritative shipment-to-PO-line mapping is configured"


class ShipmentAllocationCandidate(BaseModel):
    """Unverified allocation data for a future, explicitly approved source adapter."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)

    tenant_id: UUID
    environment: str = Field(min_length=1, max_length=40, pattern=r"^[A-Za-z0-9_-]+$")
    company_id: UUID
    purchase_order_id: UUID
    purchase_order_line_id: UUID
    shipment_provider: Literal["terminal49", "aftership", "dhl"]
    shipment_reference: str = Field(min_length=1, max_length=100)
    container_id: str | None = Field(default=None, min_length=1, max_length=100)
    item_number: str = Field(min_length=1, max_length=100)
    allocated_quantity: Decimal = Field(gt=0, max_digits=38, decimal_places=12)
    unit_of_measure: str = Field(min_length=1, max_length=30)
    evidence_source: str = Field(min_length=1, max_length=200)
    evidence_reference: str = Field(min_length=1, max_length=500)
    observed_at: AwareDatetime
    expires_at: AwareDatetime
    status: Literal["unverified"] = "unverified"

    @model_validator(mode="after")
    def validate_period(self) -> "ShipmentAllocationCandidate":
        if self.expires_at <= self.observed_at:
            raise ValueError("Allocation evidence expiry must follow its observation time")
        self.shipment_reference = normalize_reference(self.shipment_provider, self.shipment_reference)
        return self


_SHIPMENT_FIELDS = (
    "source", "kind", "shipment_provider", "shipment_reference", "event_id", "event_type",
    "observed_at", "fetched_at", "forecast_for", "planned_at", "actual_at", "delay_hours",
    "delay_status", "expires_at", "confidence",
)


def unmatched_shipment_observation(
    observation: Mapping[str, Any], *, expected_provider: str | None = None,
    expected_reference: str | None = None,
) -> dict[str, Any]:
    """Remove unverified impacts even if an upstream provider claims a match."""
    provider = observation.get("source")
    if provider not in SHIPMENT_PROVIDERS or observation.get("kind") != "shipment_event":
        raise ValueError("Invalid shipment observation")
    try:
        if observation.get("shipment_provider") != provider:
            raise ValueError("Shipment provider mismatch")
        reference = normalize_reference(provider, observation["shipment_reference"])
        if expected_provider is not None and (
            provider != expected_provider
            or reference != normalize_reference(provider, expected_reference)
        ):
            raise ValueError("Unexpected shipment reference")
        fetched_at = datetime.fromisoformat(observation["fetched_at"])
        expires_at = datetime.fromisoformat(observation["expires_at"])
        if fetched_at.utcoffset() is None or expires_at.utcoffset() is None:
            raise ValueError("Shipment timestamps must include a timezone")
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError("Invalid shipment identity or timestamps") from error
    safe = {field: observation[field] for field in _SHIPMENT_FIELDS if field in observation}
    safe["shipment_reference"] = reference
    safe["mapping_status"] = "unmatched"
    safe["mapping_reason"] = MAPPING_UNAVAILABLE
    return safe
