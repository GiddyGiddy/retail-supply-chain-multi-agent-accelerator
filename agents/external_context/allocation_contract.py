"""Contract for shipment allocation records exposed by the BC extension's read-only API.

A record states how much of one BC purchase line a source system reports as shipped
on one tracked shipment, identified by the tracking provider and that provider's own
stable reference (Terminal49 shipment ID, AfterShip tracking ID or DHL tracking number).
Reservation or outbound-demand fields are intentionally
not part of the contract: reserving stock for demand does not describe what is aboard.
"""

from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

from agents.external_context.shipment_providers import normalize_reference

CONTRACT_VERSION = "1.0"


class ShipmentAllocationRecord(BaseModel):
    """One revision of a source-reported allocation. Not verified until reconciled with BC."""

    model_config = ConfigDict(
        extra="forbid", populate_by_name=True, str_strip_whitespace=True, allow_inf_nan=False,
    )

    id: UUID
    source_system: str = Field(alias="sourceSystem", min_length=1, max_length=20)
    source_record_id: str = Field(alias="sourceRecordId", min_length=1, max_length=100)
    revision: StrictInt = Field(ge=1)
    status: Literal["Active", "Cancelled"]
    purchase_order_number: str = Field(alias="purchaseOrderNumber", min_length=1, max_length=20)
    purchase_line_number: StrictInt = Field(alias="purchaseLineNumber", gt=0)
    item_number: str = Field(alias="itemNumber", min_length=1, max_length=20)
    variant_code: str = Field(default="", alias="variantCode", max_length=10)
    unit_of_measure_code: str = Field(alias="unitOfMeasureCode", min_length=1, max_length=10)
    shipped_quantity: Decimal = Field(alias="shippedQuantity", ge=0, max_digits=38, decimal_places=12)
    shipment_provider: Literal["terminal49", "aftership", "dhl"] = Field(alias="shipmentProvider")
    shipment_reference: str = Field(alias="shipmentReference", min_length=1, max_length=100)
    container_number: str = Field(default="", alias="containerNumber", max_length=50)
    source_document_reference: str = Field(alias="sourceDocumentReference", min_length=1, max_length=100)
    observed_at: AwareDatetime = Field(alias="observedAt")
    last_modified: AwareDatetime = Field(alias="lastModifiedDateTime")
    odata_etag: str | None = Field(default=None, alias="@odata.etag")

    @field_validator("shipment_provider", mode="before")
    @classmethod
    def provider_code_case(cls, value: Any) -> Any:
        # BC Code fields are conventionally upper case.
        return value.strip().lower() if isinstance(value, str) else value

    @model_validator(mode="after")
    def active_records_carry_quantity(self) -> "ShipmentAllocationRecord":
        if self.status == "Active" and self.shipped_quantity <= 0:
            raise ValueError("An active allocation requires a positive shipped quantity")
        self.shipment_reference = normalize_reference(self.shipment_provider, self.shipment_reference)
        return self
