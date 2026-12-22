"""The hand-maintained planning file: what Business Central's standard API does not expose."""

import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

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
    delivery_cost: float = Field(default=0, ge=0)
    on_time_rate: float = Field(default=0.9, ge=0, le=1)


class PlanningItem(BaseModel):
    """Quantities are in the item's base unit of measure."""

    model_config = ConfigDict(extra="forbid")
    sku: str = Field(pattern=_CODE)
    safety_stock: int = Field(ge=0)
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


def planning_path() -> str:
    return os.getenv("REPLENISHMENT_PLANNING_FILE", "").strip()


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
