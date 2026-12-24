"""Planning parameters: Business Central item cards, overridden by a hand-maintained file.

The standard API exposes none of them. They come from the item planning page in
business-central-extension when it is published, and otherwise from the file alone.
The extension also supplies further vendors from the item's vendor catalog.
"""

import logging
import math
import os
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from src.integrations.business_central_reader import DemandSnapshot, PlanningRowView, PurchasePriceView
from src.netting import dated

logger = logging.getLogger(__name__)

MAX_BYTES = 1_000_000
MAX_VENDORS = 20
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
    # What the vendor can supply in one order, and how the goods travel.
    max_order_quantity: int | None = Field(default=None, ge=1)
    shipping_mode: str | None = Field(default=None, pattern=r"^[A-Za-z ]{1,20}$")
    # A further source from the Business Central vendor catalog; it never changes the order quantity.
    alternative: bool = False

    @model_validator(mode="after")
    def capacity_holds_the_minimum(self) -> "PlanningVendor":
        if self.max_order_quantity is not None and self.max_order_quantity < self.min_order_quantity:
            raise ValueError("max_order_quantity is below min_order_quantity")
        return self


class PlanningItem(BaseModel):
    """Quantities are in the item's base unit of measure."""

    model_config = ConfigDict(extra="forbid")
    sku: str = Field(pattern=_CODE)
    safety_stock: int = Field(ge=0)
    reorder_point: int = Field(default=0, ge=0)
    weekly_demand: int = Field(default=0, ge=0)
    currency: Literal["USD", "EUR"]
    location_code: str | None = Field(default=None, pattern=_CODE)
    vendors: list[PlanningVendor] = Field(min_length=1, max_length=MAX_VENDORS)

    @property
    def lead_time_days(self) -> int:
        """The window existing supply has to cover: the slowest vendor, not counting catalog alternatives."""
        own = [vendor for vendor in self.vendors if not vendor.alternative]
        return max(vendor.lead_time_days for vendor in own or self.vendors)


class PlanningFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[PlanningItem] = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def one_entry_per_item(self) -> "PlanningFile":
        # Stock is company-wide, so a second entry would count the same units twice.
        if len({item.sku for item in self.items}) != len(self.items):
            raise ValueError("Each SKU may appear only once")
        return self


def _price(
    prices: list[PurchasePriceView], row: PlanningRowView, base_unit: str, today: date,
) -> PurchasePriceView | None:
    """The current price for the smallest quantity, in the company currency and the item's base unit."""
    current = [
        price for price in prices
        if price.unit_cost > 0 and not price.variant_code
        and price.unit_of_measure.casefold() in ("", base_unit.casefold())
        and (price.currency_code or row.local_currency) == row.local_currency
        and (dated(price.starting_date) or today) <= today <= (dated(price.ending_date) or today)
    ]
    return min(current, key=lambda price: (price.minimum_quantity, price.unit_cost), default=None)


def from_business_central(
    rows: list[PlanningRowView], demand: DemandSnapshot | None = None, today: date | None = None,
) -> tuple[list[PlanningItem], dict[str, str]]:
    """Turn item cards into planning entries; a card that cannot be ordered safely gets a reason.

    demand adds the vendor catalog and purchase prices: a catalog vendor with a current price
    becomes an alternative to the card's vendor.
    """
    today = today or datetime.now(timezone.utc).date()
    units = {item.number: item.base_unit for item in demand.items} if demand else {}
    prices: dict[tuple[str, str], list[PurchasePriceView]] = {}
    for price in demand.purchase_prices if demand else []:
        prices.setdefault((price.item_number, price.vendor_number), []).append(price)
    catalog = sorted(demand.item_vendors if demand else [], key=lambda entry: entry.vendor_number)

    def price_of(row: PlanningRowView, vendor: str) -> PurchasePriceView | None:
        return _price(prices.get((row.number, vendor), []), row, units.get(row.number, ""), today)

    items: list[PlanningItem] = []
    problems: dict[str, str] = {}
    for row in rows:
        local, vendor_currency = row.local_currency, row.vendor_currency
        minimum = max(1, math.ceil(row.minimum_order_quantity))
        multiple = max(1, math.ceil(row.order_multiple))
        price = price_of(row, row.vendor_number)
        # A price that starts at a larger quantity does not apply to every order.
        cost = price.unit_cost if price and price.minimum_quantity <= minimum else row.last_direct_cost
        if not row.purchased:
            problems[row.number] = "Business Central replenishes it by production, assembly or transfer."
        elif row.ordering_blocked:
            problems[row.number] = "The item or its vendor is blocked for purchasing."
        elif row.lead_time_days < 0:
            problems[row.number] = "No lead time on the item vendor, item or vendor card."
        elif cost <= 0:
            problems[row.number] = "The item has no last direct cost."
        elif vendor_currency and vendor_currency != local:
            # Last direct cost is in local currency, so it cannot price a foreign-currency order.
            problems[row.number] = "The vendor uses a foreign currency. Add the item to the planning file."
        elif local not in ("USD", "EUR"):
            problems[row.number] = "Only USD and EUR orders are supported."
        else:
            try:
                card = PlanningVendor(
                    vendor_id=row.vendor_number, unit_cost=float(cost), lead_time_days=row.lead_time_days,
                    min_order_quantity=minimum, order_multiple=multiple,
                )
            except ValidationError:
                problems[row.number] = "Its Business Central values are outside the supported range."
                continue
            alternatives = []
            for entry in catalog:
                if (
                    entry.item_number != row.number or entry.vendor_number == row.vendor_number
                    or entry.blocked or entry.lead_time_days < 0
                    or (offer := price_of(row, entry.vendor_number)) is None
                ):
                    continue
                try:
                    alternatives.append(PlanningVendor(
                        vendor_id=entry.vendor_number, unit_cost=float(offer.unit_cost),
                        lead_time_days=entry.lead_time_days, order_multiple=multiple,
                        min_order_quantity=max(minimum, math.ceil(offer.minimum_quantity)), alternative=True,
                    ))
                except ValidationError:
                    logger.warning("A catalog vendor of item %s has values outside the supported range", row.number)
            try:
                items.append(PlanningItem(
                    sku=row.number, currency=local, safety_stock=math.ceil(row.safety_stock),
                    reorder_point=math.ceil(row.reorder_point),
                    vendors=[card, *alternatives[:MAX_VENDORS - 1]],
                ))
            except ValidationError:
                problems[row.number] = "Its Business Central values are outside the supported range."
    return items, problems


def planning_path() -> str:
    return os.getenv("REPLENISHMENT_PLANNING_FILE", "").strip()


def merged_items(demand: DemandSnapshot | None) -> dict[str, PlanningItem]:
    """Item cards, replaced by the planning file where it lists the item; a broken file is ignored."""
    rows = (demand.planning_rows or []) if demand else []
    items = {item.sku: item for item in from_business_central(rows, demand)[0]}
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
