"""Planning parameters: Business Central item cards, overridden by a hand-maintained file.

The standard API exposes none of them. They come from the item planning page in
business-central-extension when it is published, and otherwise from the file alone.
"""

import logging
import math
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from src.integrations.business_central_reader import PlanningRowView

logger = logging.getLogger(__name__)

MAX_BYTES = 1_000_000
_CODE = r"^[A-Za-z0-9._\-/ ]{1,20}$"


class PlanningError(RuntimeError):
    """The planning file is missing or invalid."""


class PlanningVendor(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    vendor_id: str = Field(pattern=_CODE)
    unit_cost: float = Field(ge=0)
    lead_time_days: int = Field(ge=0, le=365)
    min_order_quantity: int = Field(default=1, ge=1)
    order_multiple: int = Field(default=1, ge=1)
    delivery_cost: float = Field(default=0, ge=0)
    on_time_rate: float = Field(default=0.9, ge=0, le=1)


class PlanningItem(BaseModel):
    """Quantities are in the item's base unit of measure."""

    model_config = ConfigDict(extra="forbid")
    sku: str = Field(pattern=_CODE)
    safety_stock: int = Field(ge=0)
    reorder_point: int = Field(default=0, ge=0)
    weekly_demand: int = Field(default=0, ge=0)
    currency: Literal["USD", "EUR"]
    location_code: str | None = Field(default=None, pattern=_CODE)
    vendors: list[PlanningVendor] = Field(min_length=1, max_length=20)


class PlanningFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[PlanningItem] = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def one_entry_per_item(self) -> "PlanningFile":
        # Stock is company-wide, so a second entry would count the same units twice.
        if len({item.sku for item in self.items}) != len(self.items):
            raise ValueError("Each SKU may appear only once")
        return self


def from_business_central(rows: list[PlanningRowView]) -> tuple[list[PlanningItem], dict[str, str]]:
    """Turn item cards into planning entries; a card that cannot be ordered safely gets a reason."""
    items: list[PlanningItem] = []
    problems: dict[str, str] = {}
    for row in rows:
        local, vendor_currency = row.local_currency, row.vendor_currency
        if not row.purchased:
            problems[row.number] = "Business Central replenishes it by production, assembly or transfer."
        elif row.ordering_blocked:
            problems[row.number] = "The item or its vendor is blocked for purchasing."
        elif row.lead_time_days < 0:
            problems[row.number] = "No lead time on the item vendor, item or vendor card."
        elif row.last_direct_cost <= 0:
            problems[row.number] = "The item has no last direct cost."
        elif vendor_currency and vendor_currency != local:
            # Last direct cost is in local currency, so it cannot price a foreign-currency order.
            problems[row.number] = "The vendor uses a foreign currency. Add the item to the planning file."
        elif local not in ("USD", "EUR"):
            problems[row.number] = "Only USD and EUR orders are supported."
        else:
            try:
                items.append(PlanningItem(
                    sku=row.number, currency=local, safety_stock=math.ceil(row.safety_stock),
                    reorder_point=math.ceil(row.reorder_point),
                    vendors=[PlanningVendor(
                        vendor_id=row.vendor_number, unit_cost=float(row.last_direct_cost),
                        lead_time_days=row.lead_time_days,
                        min_order_quantity=max(1, math.ceil(row.minimum_order_quantity)),
                        order_multiple=max(1, math.ceil(row.order_multiple)),
                    )],
                ))
            except ValidationError:
                problems[row.number] = "Its Business Central values are outside the supported range."
    return items, problems


def planning_path() -> str:
    return os.getenv("REPLENISHMENT_PLANNING_FILE", "").strip()


def merged_items(rows: list[PlanningRowView] | None) -> dict[str, PlanningItem]:
    """Item cards, replaced by the planning file where it lists the item; a broken file is ignored."""
    items = {item.sku: item for item in from_business_central(rows or [])[0]}
    if planning_path():
        try:
            items.update({item.sku: item for item in load_planning().items})
        except PlanningError as error:
            logger.warning("The planning file is ignored for delay and exception options: %s", error)
    return items


def load_planning() -> PlanningFile:
    path = planning_path()
    if not path:
        raise PlanningError("REPLENISHMENT_PLANNING_FILE is not set")
    try:
        with Path(path).open("rb") as handle:
            raw = handle.read(MAX_BYTES + 1)
    except OSError as error:
        raise PlanningError("The planning file could not be read") from error
    if len(raw) > MAX_BYTES:
        raise PlanningError("The planning file is too large")
    try:
        return PlanningFile.model_validate_json(raw.removeprefix(b"\xef\xbb\xbf"))
    except ValidationError as error:
        first = error.errors()[0]
        where = ".".join(str(part) for part in first["loc"]) or "file"
        raise PlanningError(f"The planning file is invalid at {where}: {first['msg']}") from error
