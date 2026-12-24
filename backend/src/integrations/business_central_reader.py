"""Read-only Business Central purchase order access."""

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urljoin, urlsplit
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, ValidationError

from agents.external_context.http_settings import tls_verify
from agents.tools.business_central import API_HOST, SCOPE, TOKEN_URL

logger = logging.getLogger(__name__)

MAX_PAGES = 100
MAX_ORDERS = 1000
PURCHASE_LINE_FIELDS = (
    "id,documentId,sequence,lineType,lineObjectNumber,itemId,itemVariantId,locationId,"
    "unitOfMeasureCode,quantity,receivedQuantity,expectedReceiptDate"
)
SALES_LINE_FIELDS = (
    "documentId,sequence,lineType,lineObjectNumber,itemVariantId,locationId,"
    "unitOfMeasureCode,quantity,shippedQuantity,shipmentDate,unitPrice"
)
# Customer numbers only: names, addresses and contact details are deliberately not read.
SALES_ORDER_FIELDS = (
    "id,number,customerNumber,orderDate,requestedDeliveryDate,externalDocumentNumber,partialShipping,currencyCode"
)


def _history_weeks() -> int:
    if os.getenv("DEMAND_FORECAST_ENABLED", "").strip().lower() != "true":
        return 0
    try:
        weeks = int(os.getenv("FORECAST_HISTORY_WEEKS", "26"))
    except ValueError:
        return 26
    return weeks if 4 <= weeks <= 104 else 26


class BusinessCentralReadError(RuntimeError):
    """The read-only integration could not safely return a complete result."""


class BusinessCentralReadConfigError(BusinessCentralReadError):
    """The read-only integration is disabled or misconfigured."""


class BusinessCentralOrderNotFound(BusinessCentralReadError):
    """The purchase order is gone: deleted, or posted and removed by Business Central."""


@dataclass(frozen=True)
class BusinessCentralReadConfig:
    tenant_id: str
    environment: str
    company_id: str
    client_id: str
    client_secret: str
    enabled: bool = False
    planning_api: bool = False
    location_planning: bool = False
    order_details: bool = False
    # Weeks of posted sales to read for the forecast; 0 reads none.
    history_weeks: int = 0

    @classmethod
    def from_env(cls) -> "BusinessCentralReadConfig":
        return cls(
            tenant_id=os.getenv("BC_TENANT_ID", ""),
            environment=os.getenv("BC_ENVIRONMENT", ""),
            company_id=os.getenv("BC_COMPANY_ID", ""),
            client_id=os.getenv("BC_READ_CLIENT_ID", ""),
            client_secret=os.getenv("BC_READ_CLIENT_SECRET", ""),
            enabled=os.getenv("BC_READ_ENABLED", "").strip().lower() == "true",
            planning_api=os.getenv("BC_PLANNING_API_ENABLED", "").strip().lower() == "true",
            location_planning=os.getenv("BC_LOCATION_PLANNING_ENABLED", "").strip().lower() == "true",
            # Customer priority and order comments are only needed for order priority.
            order_details=os.getenv("ORDER_PRIORITY_ENABLED", "").strip().lower() == "true",
            history_weeks=_history_weeks(),
        )

    def validate(self) -> None:
        if not self.enabled:
            raise BusinessCentralReadConfigError("Business Central read-only access is disabled")
        if not all((self.tenant_id, self.environment, self.company_id, self.client_id, self.client_secret)):
            raise BusinessCentralReadConfigError("Business Central read-only access is not fully configured")
        try:
            UUID(self.tenant_id)
            UUID(self.company_id)
            client_id = UUID(self.client_id)
            write_client_id = os.getenv("BC_CLIENT_ID", "")
            if write_client_id and UUID(write_client_id) == client_id:
                raise BusinessCentralReadConfigError("The read-only identity must differ from the purchasing identity")
        except ValueError as error:
            raise BusinessCentralReadConfigError("Business Central read-only identifiers are invalid") from error
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", self.environment):
            raise BusinessCentralReadConfigError("Business Central environment name is invalid")
    @property
    def company_url(self) -> str:
        return f"{API_HOST}/v2.0/{self.tenant_id}/{self.environment}/api/v2.0/companies({self.company_id})"

    @property
    def planning_url(self) -> str:
        """The custom API published by the business-central-extension in this repository."""
        return (
            f"{API_HOST}/v2.0/{self.tenant_id}/{self.environment}"
            f"/api/inventarmind/planning/v1.0/companies({self.company_id})"
        )


class _Order(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    id: UUID
    number: str = Field(min_length=1)
    status: str
    last_modified: datetime | None = Field(default=None, alias="lastModifiedDateTime")
    etag: str | None = Field(default=None, alias="@odata.etag")


class _Line(BaseModel):
    model_config = ConfigDict(populate_by_name=True, allow_inf_nan=False)
    id: UUID
    document_id: UUID = Field(alias="documentId")
    sequence: StrictInt = Field(gt=0)
    line_type: str = Field(alias="lineType")
    item_number: str = Field(min_length=1, alias="lineObjectNumber")
    item_id: UUID | None = Field(default=None, alias="itemId")
    item_variant_id: UUID | None = Field(default=None, alias="itemVariantId")
    location_id: UUID | None = Field(default=None, alias="locationId")
    unit_of_measure: str | None = Field(default=None, alias="unitOfMeasureCode")
    quantity: Decimal
    received_quantity: Decimal = Field(alias="receivedQuantity")
    expected_receipt_date: date | None = Field(default=None, alias="expectedReceiptDate")
    etag: str | None = Field(default=None, alias="@odata.etag")


class PurchaseOrderLineView(BaseModel):
    id: UUID
    sequence: int | None = None
    item_number: str
    item_id: UUID | None
    item_variant_id: UUID | None
    location_id: UUID | None
    unit_of_measure: str | None
    quantity: Decimal
    received_quantity: Decimal
    expected_receipt_date: date | None
    etag: str | None
    # Set on unreleased receipts, which are listed without their order header.
    order_number: str | None = None


class PurchaseOrderView(BaseModel):
    id: UUID
    number: str
    status: str
    last_modified: datetime | None
    etag: str | None = None
    lines: list[PurchaseOrderLineView]


class _Item(BaseModel):
    model_config = ConfigDict(populate_by_name=True, allow_inf_nan=False)
    number: str = Field(min_length=1)
    inventory: Decimal
    base_unit: str | None = Field(default=None, alias="baseUnitOfMeasureCode")
    blocked: StrictBool = False
    display_name: str | None = Field(default=None, alias="displayName")


class _SalesOrder(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    id: UUID
    number: str = Field(min_length=1)
    customer_number: str | None = Field(default=None, alias="customerNumber")
    order_date: date | None = Field(default=None, alias="orderDate")
    requested_delivery_date: date | None = Field(default=None, alias="requestedDeliveryDate")
    external_document_number: str | None = Field(default=None, alias="externalDocumentNumber")
    partial_shipping: bool | None = Field(default=None, alias="partialShipping")
    currency_code: str | None = Field(default=None, alias="currencyCode")


class _SalesLine(BaseModel):
    model_config = ConfigDict(populate_by_name=True, allow_inf_nan=False)
    document_id: UUID = Field(alias="documentId")
    sequence: StrictInt = Field(gt=0)
    item_number: str = Field(min_length=1, alias="lineObjectNumber")
    item_variant_id: UUID | None = Field(default=None, alias="itemVariantId")
    location_id: UUID | None = Field(default=None, alias="locationId")
    unit_of_measure: str | None = Field(default=None, alias="unitOfMeasureCode")
    quantity: Decimal
    shipped_quantity: Decimal = Field(alias="shippedQuantity")
    shipment_date: date | None = Field(default=None, alias="shipmentDate")
    unit_price: Decimal | None = Field(default=None, alias="unitPrice")


class ItemStockView(BaseModel):
    number: str
    inventory: Decimal
    base_unit: str | None
    blocked: bool = False
    display_name: str | None = None


class SalesLineView(BaseModel):
    order_number: str
    sequence: int
    item_number: str
    item_variant_id: UUID | None
    location_id: UUID | None
    unit_of_measure: str | None
    quantity: Decimal
    shipped_quantity: Decimal
    shipment_date: date | None
    # From the order header; None in snapshots saved before these were read.
    customer_number: str | None = None
    order_date: date | None = None
    requested_delivery_date: date | None = None
    external_document_number: str | None = None
    partial_shipping: bool | None = None
    # The order's price per unit in its own currency; "" is the company's.
    unit_price: Decimal | None = None
    currency_code: str | None = None


class PlanningRowView(BaseModel):
    """One row of the extension's item planning page; quantities are in the base unit."""

    model_config = ConfigDict(populate_by_name=True, allow_inf_nan=False)
    number: str = Field(min_length=1)
    vendor_number: str = Field(alias="vendorNumber")
    reorder_point: Decimal = Field(alias="reorderPoint")
    safety_stock: Decimal = Field(alias="safetyStockQuantity")
    minimum_order_quantity: Decimal = Field(alias="minimumOrderQuantity")
    order_multiple: Decimal = Field(alias="orderMultiple")
    last_direct_cost: Decimal = Field(alias="lastDirectCost")
    lead_time_days: StrictInt = Field(alias="leadTimeDays")
    vendor_currency: str = Field(alias="vendorCurrencyCode")
    local_currency: str = Field(alias="localCurrencyCode")
    purchased: StrictBool
    ordering_blocked: StrictBool = Field(alias="orderingBlocked")


class ItemVendorView(BaseModel):
    """One entry of an item's vendor catalog, from extension 1.6."""

    model_config = ConfigDict(populate_by_name=True)
    item_number: str = Field(alias="itemNumber")
    vendor_number: str = Field(min_length=1, alias="vendorNumber")
    # -1 means Business Central has no lead time for this vendor and item.
    lead_time_days: StrictInt = Field(alias="leadTimeDays")
    blocked: StrictBool


class PurchasePriceView(BaseModel):
    """One purchase price of a vendor for an item, from extension 1.6."""

    model_config = ConfigDict(populate_by_name=True, allow_inf_nan=False)
    item_number: str = Field(alias="itemNumber")
    vendor_number: str = Field(alias="vendorNumber")
    variant_code: str = Field(default="", alias="variantCode")
    unit_of_measure: str = Field(default="", alias="unitOfMeasureCode")
    # "" is the company's local currency.
    currency_code: str = Field(default="", alias="currencyCode")
    minimum_quantity: Decimal = Field(alias="minimumQuantity")
    unit_cost: Decimal = Field(alias="directUnitCost")
    starting_date: date | None = Field(default=None, alias="startingDate")
    ending_date: date | None = Field(default=None, alias="endingDate")


class LocationStockView(BaseModel):
    model_config = ConfigDict(populate_by_name=True, allow_inf_nan=False)
    item_number: str = Field(alias="itemNumber")
    location_code: str = Field(default="", alias="locationCode")
    quantity: Decimal
    in_transit: StrictBool = Field(default=False, alias="inTransit")


class LocationSafetyView(BaseModel):
    model_config = ConfigDict(populate_by_name=True, allow_inf_nan=False)
    item_number: str = Field(alias="itemNumber")
    location_code: str = Field(default="", alias="locationCode")
    safety_stock: Decimal = Field(alias="safetyStockQuantity")


class TransferLineView(BaseModel):
    """Quantities are in the base unit."""

    model_config = ConfigDict(populate_by_name=True, allow_inf_nan=False)
    document_number: str = Field(alias="documentNumber")
    item_number: str = Field(alias="itemNumber")
    from_location: str = Field(alias="fromLocationCode")
    to_location: str = Field(alias="toLocationCode")
    # Not yet shipped, and shipped but not yet received.
    outstanding_quantity: Decimal = Field(alias="outstandingQuantity")
    in_transit_quantity: Decimal = Field(alias="inTransitQuantity")
    shipment_date: date | None = Field(default=None, alias="shipmentDate")
    receipt_date: date | None = Field(default=None, alias="receiptDate")


class TransferRouteView(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    from_location: str = Field(alias="fromLocationCode")
    to_location: str = Field(alias="toLocationCode")
    # -1 means Business Central has no shipping time for the route.
    transit_days: StrictInt = Field(alias="transitDays")


class LocationSnapshot(BaseModel):
    """Stock and movements per location. Location code "" means no location."""

    # Purchase and sales lines carry location IDs; everything else uses codes.
    codes: dict[str, str]
    stock: list[LocationStockView]
    safety: list[LocationSafetyView]
    transfers: list[TransferLineView]
    routes: list[TransferRouteView]


class WeeklySalesView(BaseModel):
    """Net posted sales of one item at one location in the week starting on a Monday."""

    item_number: str
    # "" where the entry has no location or the history came without locations.
    location_code: str
    week_start: date
    quantity: Decimal


class DemandSnapshot(BaseModel):
    """Company-wide stock, unshipped sales and unreleased purchases for the requested items."""

    items: list[ItemStockView]
    sales_lines: list[SalesLineView]
    requested_items: list[str] = Field(default_factory=list)
    unreleased_receipts: list[PurchaseOrderLineView] = Field(default_factory=list)
    # None means the planning page was not read, which differs from "no planned items".
    planning_rows: list[PlanningRowView] | None = None
    # From extension 1.6: further vendors of the planned items and what they charge.
    item_vendors: list[ItemVendorView] = Field(default_factory=list)
    purchase_prices: list[PurchasePriceView] = Field(default_factory=list)
    vendor_offers_error: str | None = None
    locations: LocationSnapshot | None = None
    locations_error: str | None = None
    # From extension 1.4, for order priority.
    customer_priorities: dict[str, int] = Field(default_factory=dict)
    order_comments: dict[str, list[str]] = Field(default_factory=dict)
    order_details_error: str | None = None
    # Posted sales history for the forecast, from the first Monday of the window.
    weekly_sales: list[WeeklySalesView] = Field(default_factory=list)
    history_start: date | None = None
    history_by_location: bool = False
    history_error: str | None = None


class OpenPurchaseOrders(BaseModel):
    company_id: UUID
    fetched_at: datetime
    orders: list[PurchaseOrderView]
    demand: DemandSnapshot | None = None
    demand_error: str | None = None


class DraftLineView(BaseModel):
    item_number: str
    quantity: Decimal
    received_quantity: Decimal
    unit_of_measure: str | None
    expected_receipt_date: date | None


class DraftOrderView(BaseModel):
    """A purchase order not yet released, so still counted as incoming supply."""

    number: str
    status: str
    vendor_number: str = ""
    order_date: date | None = None
    last_modified: datetime | None = None
    lines: list[DraftLineView]


class _ItemUnit(BaseModel):
    model_config = ConfigDict(populate_by_name=True, allow_inf_nan=False)
    item_number: str = Field(alias="itemNumber")
    code: str
    quantity_per_unit: Decimal = Field(alias="quantityPerUnit", gt=0)


class _DetailLine(BaseModel):
    model_config = ConfigDict(populate_by_name=True, allow_inf_nan=False)
    item_number: str = Field(alias="lineObjectNumber")
    quantity: Decimal
    unit_cost: Decimal = Field(alias="directUnitCost")
    unit_of_measure: str | None = Field(default=None, alias="unitOfMeasureCode")
    expected_receipt_date: date | None = Field(default=None, alias="expectedReceiptDate")


class PurchaseOrderDetail(BaseModel):
    """One order with prices, for comparing with what the supplier confirmed."""

    number: str
    status: str
    vendor_number: str = ""
    currency_code: str = ""
    requested_date: date | None = None
    lines: list[_DetailLine]


class BusinessCentralReadClient:
    def __init__(
        self, config: BusinessCentralReadConfig, *, transport: httpx.BaseTransport | None = None
    ) -> None:
        config.validate()
        self.config = config
        try:
            verify = tls_verify()
        except ImportError as error:
            raise BusinessCentralReadConfigError(
                "EXTERNAL_CONTEXT_SYSTEM_CA_STORE is set but the truststore package is not installed"
            ) from error
        self._http = httpx.Client(transport=transport, timeout=20.0, follow_redirects=False, verify=verify)

    def __enter__(self) -> "BusinessCentralReadClient":
        return self

    def __exit__(self, *args: object) -> None:
        self._http.close()

    def _access_token(self) -> str:
        try:
            response = self._http.post(
                TOKEN_URL.format(tenant=self.config.tenant_id),
                data={
                    "grant_type": "client_credentials",
                    "client_id": self.config.client_id,
                    "client_secret": self.config.client_secret,
                    "scope": SCOPE,
                },
            )
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as error:
            raise BusinessCentralReadError("Business Central read-only authentication failed") from error
        token = body.get("access_token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not token:
            raise BusinessCentralReadError("Business Central read-only authentication returned an invalid token")
        return token

    def _pages(
        self, path: str, token: str, *, fields: str | None, base: str | None = None, expand: str | None = None,
        where: str | None = None,
    ) -> list[dict[str, Any]]:
        initial_url = f"{base or self.config.company_url}/{path}"
        expected = urlsplit(initial_url)
        first = httpx.URL(initial_url)
        if fields:
            first = first.copy_add_param("$select", fields)
        if where:
            first = first.copy_add_param("$filter", where)
        url = str(first.copy_add_param("$expand", expand) if expand else first)
        visited: set[str] = set()
        rows: list[dict[str, Any]] = []
        for _ in range(MAX_PAGES):
            if url in visited:
                raise BusinessCentralReadError("Business Central returned a repeated pagination link")
            visited.add(url)
            try:
                response = self._http.get(url, headers={"Authorization": f"Bearer {token}"})
                response.raise_for_status()
                body = json.loads(response.content, parse_float=Decimal)
            except (httpx.HTTPError, ValueError) as error:
                raise BusinessCentralReadError("Business Central read request failed") from error
            if not isinstance(body, dict) or not isinstance(body.get("value"), list):
                raise BusinessCentralReadError("Business Central returned an invalid collection")
            if any(not isinstance(row, dict) for row in body["value"]):
                raise BusinessCentralReadError("Business Central returned an invalid collection row")
            rows.extend(body["value"])
            if "@odata.nextLink" not in body:
                return rows
            link = body["@odata.nextLink"]
            if not isinstance(link, str) or not link or len(link) > 8192:
                raise BusinessCentralReadError("Business Central returned an invalid pagination link")
            try:
                url = urljoin(url, link)
                parsed = urlsplit(url)
            except ValueError as error:
                raise BusinessCentralReadError("Business Central returned an invalid pagination link") from error
            if (parsed.scheme, parsed.netloc, parsed.path) != (expected.scheme, expected.netloc, expected.path) or parsed.fragment:
                raise BusinessCentralReadError("Business Central returned an unsafe pagination link")
        raise BusinessCentralReadError("Business Central pagination limit reached; results are incomplete")

    def _lines(self, raw: dict[str, Any], parent: str, order_id: UUID, token: str, fields: str) -> list[dict[str, Any]]:
        """Lines arrive with their order; read them separately only if they are missing or paged."""
        child = f"{parent.removesuffix('s')}Lines"
        lines = raw.get(child)
        if isinstance(lines, list) and f"{child}@odata.nextLink" not in raw:
            if any(not isinstance(line, dict) for line in lines):
                raise BusinessCentralReadError("Business Central returned an invalid collection row")
            return lines
        return self._pages(f"{parent}({order_id})/{child}", token, fields=fields)

    def _planned_rows(self, token: str) -> list[PlanningRowView]:
        """Items with a vendor and a reorder point or safety stock set in Business Central."""
        rows = [
            PlanningRowView.model_validate(raw)
            for raw in self._pages(
                "itemPlanningParameters", token, base=self.config.planning_url,
                fields=(
                    "number,vendorNumber,reorderPoint,safetyStockQuantity,minimumOrderQuantity,orderMultiple,"
                    "lastDirectCost,leadTimeDays,vendorCurrencyCode,localCurrencyCode,purchased,orderingBlocked"
                ),
            )
        ]
        planned = [row for row in rows if row.vendor_number and (row.reorder_point > 0 or row.safety_stock > 0)]
        if len(planned) > MAX_ORDERS:
            raise BusinessCentralReadError("Business Central planned item limit reached; results are incomplete")
        return planned

    def _vendor_offers(
        self, token: str, item_numbers: set[str],
    ) -> tuple[list[ItemVendorView], list[PurchasePriceView]]:
        """Vendor catalog and purchase prices of the planned items, from extension 1.6."""

        def page(path: str, model: type[BaseModel]) -> list:
            return [
                model.model_validate(raw)
                for raw in self._pages(path, token, fields=None, base=self.config.planning_url)
                if raw.get("itemNumber") in item_numbers
            ]

        try:
            return page("itemVendors", ItemVendorView), page("purchasePrices", PurchasePriceView)
        except ValidationError as error:
            raise BusinessCentralReadError("Business Central returned invalid vendor data") from error

    def _locations(self, token: str, item_numbers: set[str]) -> LocationSnapshot:
        """Stock and movements per location, from the extension's read-only API objects."""

        def extension(path: str, model: type[BaseModel]) -> list:
            # No $select: the rows are small and API queries differ in what they accept.
            return [model.model_validate(raw) for raw in self._pages(
                path, token, fields=None, base=self.config.planning_url,
            )]

        try:
            codes = {
                str(row["id"]).lower(): str(row["code"])
                for row in self._pages("locations", token, fields="id,code")
            }
            return LocationSnapshot(
                codes=codes,
                stock=[row for row in extension("locationStocks", LocationStockView) if row.item_number in item_numbers],
                safety=[
                    row for row in extension("locationPlanningParameters", LocationSafetyView)
                    if row.item_number in item_numbers
                ],
                transfers=[
                    row for row in extension("openTransferLines", TransferLineView)
                    if row.item_number in item_numbers
                    and (row.outstanding_quantity > 0 or row.in_transit_quantity > 0)
                ],
                routes=extension("transferRouteTimes", TransferRouteView),
            )
        except (ValidationError, KeyError) as error:
            raise BusinessCentralReadError("Business Central returned invalid location data") from error

    def read_demand(self, item_numbers: set[str]) -> DemandSnapshot:
        token = self._access_token()
        try:
            planning_rows = self._planned_rows(token) if self.config.planning_api else None
            item_numbers = item_numbers | {row.number for row in planning_rows or []}
            items = [
                _Item.model_validate(raw)
                for raw in self._pages(
                    "items", token, fields="number,displayName,inventory,baseUnitOfMeasureCode,blocked",
                )
                if raw.get("number") in item_numbers
            ]
            unreleased_receipts = []
            # Draft orders are not yet "open", but ignoring them would order the same goods twice.
            # The header flags fullyReceived and fullyShipped are not used: Business Central reports
            # them as true on unreleased orders that have nothing received or shipped.
            for raw in self._pages(
                "purchaseOrders", token, fields="id,number,status",
                expand=f"purchaseOrderLines($select={PURCHASE_LINE_FIELDS})",
            ):
                order = _Order.model_validate(raw)
                if order.status == "Open":
                    continue
                unreleased_receipts.extend(
                    line.model_copy(update={"order_number": order.number})
                    for line in self._item_lines(raw, order.id, token)
                    if line.item_number in item_numbers and line.quantity > line.received_quantity
                )
            headers = self._pages(
                "salesOrders", token, fields=SALES_ORDER_FIELDS,
                expand=f"salesOrderLines($select={SALES_LINE_FIELDS})",
            )
            orders = [(_SalesOrder.model_validate(raw), raw) for raw in headers]
            if len(orders) > MAX_ORDERS:
                raise BusinessCentralReadError("Business Central sales order limit reached; results are incomplete")
            sales_lines = []
            for order, header in orders:
                for raw in self._lines(header, "salesOrders", order.id, token, SALES_LINE_FIELDS):
                    if raw.get("lineType") != "Item" or raw.get("lineObjectNumber") not in item_numbers:
                        continue
                    line = _SalesLine.model_validate(raw)
                    if line.document_id != order.id:
                        raise BusinessCentralReadError("Business Central returned an ambiguous sales order line")
                    if line.quantity > line.shipped_quantity:
                        sales_lines.append(SalesLineView(
                            order_number=order.number, **line.model_dump(exclude={"document_id"}),
                            **order.model_dump(exclude={"id", "number"}),
                        ))
        except ValidationError as error:
            raise BusinessCentralReadError("Business Central returned invalid stock or sales data") from error
        item_vendors, prices, offers_error = [], [], None
        if planning_rows:
            try:
                item_vendors, prices = self._vendor_offers(token, {row.number for row in planning_rows})
            except BusinessCentralReadError as error:
                # Alternatives only add choice, so planning goes on, for example before extension 1.6.
                offers_error = str(error)
                logger.warning("Alternative vendors are not available (extension 1.6): %s", error)
        locations, locations_error = None, None
        if self.config.location_planning:
            try:
                locations = self._locations(token, item_numbers)
            except BusinessCentralReadError as error:
                # Location data only adds advice, so its absence must not stop planning.
                locations_error = str(error)
        priorities, comments, details_error = {}, {}, None
        if self.config.order_details and self.config.planning_api:
            try:
                priorities, comments = self._order_details(token, sales_lines)
            except BusinessCentralReadError as error:
                # Priority is advice too, for example before extension 1.4 is published.
                details_error = str(error)
        weekly, start, by_location, history_error = [], None, False, None
        if self.config.history_weeks:
            try:
                weekly, start, by_location = self._sales_history(token, item_numbers, datetime.now(timezone.utc).date())
            except BusinessCentralReadError as error:
                # Without history the forecast is simply not made.
                history_error = str(error)
        return DemandSnapshot(
            items=[ItemStockView(**item.model_dump()) for item in items], sales_lines=sales_lines,
            requested_items=sorted(item_numbers), unreleased_receipts=unreleased_receipts,
            planning_rows=planning_rows, locations=locations, locations_error=locations_error,
            item_vendors=item_vendors, purchase_prices=prices, vendor_offers_error=offers_error,
            customer_priorities=priorities, order_comments=comments, order_details_error=details_error,
            weekly_sales=weekly, history_start=start, history_by_location=by_location, history_error=history_error,
        )

    def _sales_history(
        self, token: str, item_numbers: set[str], today: date,
    ) -> tuple[list[WeeklySalesView], date, bool]:
        """Net weekly sales: by location from extension 1.5, else company-wide from the item ledger."""
        monday = today - timedelta(days=today.weekday())
        start = monday - timedelta(weeks=self.config.history_weeks)
        rows, by_location = None, False
        if self.config.planning_api:
            try:
                rows = self._pages(
                    "itemSalesHistory", token, fields="itemNumber,locationCode,postingDate,quantity",
                    base=self.config.planning_url, where=f"postingDate ge {start.isoformat()}",
                )
                by_location = True
            except BusinessCentralReadError as error:
                logger.warning("Sales history by location is not available (extension 1.5): %s", error)
        if rows is None:
            rows = self._pages(
                "itemLedgerEntries", token, fields="itemNumber,entryType,postingDate,quantity",
                where=f"entryType eq 'Sale' and postingDate ge {start.isoformat()}",
            )
        totals: dict[tuple[str, str, date], Decimal] = {}
        try:
            for row in rows:
                if row["itemNumber"] not in item_numbers or row.get("entryType", "Sale") != "Sale":
                    continue
                day = date.fromisoformat(str(row["postingDate"]))
                key = (row["itemNumber"], str(row.get("locationCode") or ""), day - timedelta(days=day.weekday()))
                # Sales are negative in the ledger; returns net them off.
                totals[key] = totals.get(key, Decimal(0)) - Decimal(str(row["quantity"]))
        except (KeyError, TypeError, ValueError, InvalidOperation) as error:
            raise BusinessCentralReadError("Business Central returned invalid sales history") from error
        weekly = [
            WeeklySalesView(item_number=item, location_code=location, week_start=week, quantity=quantity)
            for (item, location, week), quantity in sorted(totals.items())
        ]
        return weekly, start, by_location

    def _order_details(
        self, token: str, sales_lines: list[SalesLineView],
    ) -> tuple[dict[str, int], dict[str, list[str]]]:
        """Customer priority and order comments for the orders in the snapshot, from extension 1.4."""
        customers = {line.customer_number for line in sales_lines}
        orders = {line.order_number for line in sales_lines}

        def page(path: str) -> list[dict[str, Any]]:
            return self._pages(path, token, fields=None, base=self.config.planning_url)

        try:
            priorities = {
                str(row["customerNumber"]): int(row["priority"])
                for row in page("customerPriorities") if row["customerNumber"] in customers
            }
            comments: dict[str, list[str]] = {}
            for row in sorted(page("salesOrderComments"), key=lambda row: (row["orderNumber"], row["lineNumber"])):
                if row["orderNumber"] in orders and str(row["comment"]).strip():
                    comments.setdefault(row["orderNumber"], []).append(str(row["comment"]).strip())
        except (KeyError, TypeError, ValueError) as error:
            raise BusinessCentralReadError("Business Central returned invalid order detail data") from error
        return priorities, comments

    def list_draft_orders(self) -> list[DraftOrderView]:
        """Unreleased purchase orders with something still to receive."""
        token = self._access_token()
        drafts = []
        try:
            headers = self._pages(
                "purchaseOrders", token, fields="id,number,status,vendorNumber,orderDate,lastModifiedDateTime",
                expand=f"purchaseOrderLines($select={PURCHASE_LINE_FIELDS})",
            )
            if len(headers) > MAX_ORDERS:
                raise BusinessCentralReadError("Business Central order limit reached; results are incomplete")
            for raw in headers:
                order = _Order.model_validate(raw)
                if order.status == "Open":
                    continue
                lines = [
                    DraftLineView(**line.model_dump(include=set(DraftLineView.model_fields)))
                    for line in self._item_lines(raw, order.id, token) if line.quantity > line.received_quantity
                ]
                if lines:
                    drafts.append(DraftOrderView(
                        number=order.number, status=order.status, vendor_number=raw.get("vendorNumber") or "",
                        order_date=raw.get("orderDate") or None, last_modified=order.last_modified, lines=lines,
                    ))
        except ValidationError as error:
            raise BusinessCentralReadError("Business Central returned invalid purchase order data") from error
        return drafts

    def item_units(self, item_numbers: set[str]) -> dict[str, dict[str, Decimal]]:
        """Each item's units and how many base units one holds, from the extension's API page."""
        token = self._access_token()
        try:
            rows = [
                _ItemUnit.model_validate(raw)
                for raw in self._pages("itemUnitsOfMeasure", token, fields=None, base=self.config.planning_url)
            ]
        except ValidationError as error:
            raise BusinessCentralReadError("Business Central returned invalid unit data") from error
        units: dict[str, dict[str, Decimal]] = {}
        for row in rows:
            if row.item_number in item_numbers:
                units.setdefault(row.item_number, {})[row.code.strip().upper()] = row.quantity_per_unit
        return units

    def read_vendor_email(self, number: str) -> str:
        """The email address on the vendor card, or "" if there is none."""
        if not re.fullmatch(r"[A-Za-z0-9._\-/ ]{1,20}", number):
            raise BusinessCentralReadError("The vendor number is not a valid Business Central code")
        token = self._access_token()
        try:
            response = self._http.get(
                f"{self.config.company_url}/vendors", headers={"Authorization": f"Bearer {token}"},
                params={"$filter": f"number eq '{number}'", "$select": "number,email", "$top": "1"},
            )
            response.raise_for_status()
            rows = response.json()["value"]
            return str(rows[0].get("email") or "").strip().lower() if rows else ""
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as error:
            raise BusinessCentralReadError("The vendor card could not be read") from error

    def read_purchase_order(self, order_id: str) -> PurchaseOrderDetail:
        token = self._access_token()
        try:
            url = f"{self.config.company_url}/purchaseOrders({UUID(order_id)})"
            response = self._http.get(url, headers={"Authorization": f"Bearer {token}"}, params={
                "$select": "number,status,vendorNumber,currencyCode,requestedReceiptDate",
                "$expand": (
                    "purchaseOrderLines($select=lineType,lineObjectNumber,quantity,directUnitCost,"
                    "unitOfMeasureCode,expectedReceiptDate)"
                ),
            })
            if response.status_code == 404:
                raise BusinessCentralOrderNotFound("The purchase order no longer exists in Business Central")
            response.raise_for_status()
            body = json.loads(response.content, parse_float=Decimal)
            rows = body["purchaseOrderLines"]
            if "purchaseOrderLines@odata.nextLink" in body:
                raise BusinessCentralReadError("Business Central returned incomplete order lines")
            return PurchaseOrderDetail(
                number=body["number"], status=body["status"], vendor_number=body.get("vendorNumber") or "",
                currency_code=body.get("currencyCode") or "",
                requested_date=body.get("requestedReceiptDate"),
                lines=[_DetailLine.model_validate(row) for row in rows if row.get("lineType") == "Item"],
            )
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as error:
            raise BusinessCentralReadError("Business Central purchase order could not be read") from error

    def list_open_item_orders(self) -> OpenPurchaseOrders:
        token = self._access_token()
        orders: list[PurchaseOrderView] = []
        seen_orders: set[UUID] = set()
        try:
            headers = self._pages(
                "purchaseOrders", token, fields="id,number,status,lastModifiedDateTime",
                expand=f"purchaseOrderLines($select={PURCHASE_LINE_FIELDS})",
            )
            if len(headers) > MAX_ORDERS:
                raise BusinessCentralReadError("Business Central order limit reached; results are incomplete")
            for raw in headers:
                order = _Order.model_validate(raw)
                if order.id in seen_orders:
                    raise BusinessCentralReadError("Business Central returned a duplicate purchase order")
                seen_orders.add(order.id)
                if order.status != "Open":
                    continue
                lines = self._item_lines(raw, order.id, token)
                if any(line.quantity > line.received_quantity for line in lines):
                    orders.append(PurchaseOrderView(
                        id=order.id, number=order.number, status=order.status,
                        last_modified=order.last_modified, etag=order.etag, lines=lines,
                    ))
        except ValidationError as error:
            raise BusinessCentralReadError("Business Central returned invalid purchase order data") from error
        return OpenPurchaseOrders(
            company_id=UUID(self.config.company_id),
            fetched_at=datetime.now(timezone.utc),
            orders=orders,
        )

    def _item_lines(self, header: dict[str, Any], order_id: UUID, token: str) -> list[PurchaseOrderLineView]:
        lines = []
        seen_lines: set[UUID] = set()
        for raw_line in self._lines(header, "purchaseOrders", order_id, token, PURCHASE_LINE_FIELDS):
            if raw_line.get("lineType") != "Item":
                if not isinstance(raw_line.get("lineType"), str):
                    raise BusinessCentralReadError("Business Central returned a line without a type")
                continue
            line = _Line.model_validate(raw_line)
            if line.document_id != order_id or line.id in seen_lines:
                raise BusinessCentralReadError("Business Central returned an ambiguous purchase order line")
            seen_lines.add(line.id)
            lines.append(PurchaseOrderLineView(
                id=line.id, sequence=line.sequence, item_number=line.item_number, item_id=line.item_id,
                item_variant_id=line.item_variant_id, location_id=line.location_id,
                unit_of_measure=line.unit_of_measure, quantity=line.quantity,
                received_quantity=line.received_quantity,
                expected_receipt_date=line.expected_receipt_date, etag=line.etag,
            ))
        return lines
