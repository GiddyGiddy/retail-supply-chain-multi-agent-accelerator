"""Compare a supplier's order confirmation with the draft purchase order in Business Central.

Read-only towards Business Central. The result is advice: a person still releases or changes the order.
"""

from datetime import date
from decimal import Decimal
from typing import Any

from agents.procurement_vendor.vendor_confirmation import Extraction, ambiguous_date
from src.data_quality.allocation_validation import unit_aliases
from src.integrations.business_central_reader import PurchaseOrderDetail

PIECE_UNITS = {"PCS", "PC", "PIECE", "PIECES", "ST", "STK", "STÜCK", "EA", "EACH", "UNIT", "UNITS"}
PRICE_TOLERANCE = Decimal("0.005")
LABELS = {
    "po_number": "purchase order number", "quantity": "quantity", "unit_price": "unit price",
    "currency": "currency", "unit_of_measure": "unit", "minimum_order_quantity": "minimum order quantity",
    "delivery_date": "delivery date", "shipping_date": "shipping date",
}


def _number(value: Decimal) -> str:
    return f"{value.normalize():f}"


def _money(currency: str, value: Decimal) -> str:
    text = _number(value)
    return f"{currency} {text if len(text.partition('.')[2]) > 2 else format(value, '.2f')}"


def _unit(value: str) -> str:
    key = "".join(value.split()).upper().rstrip(".")
    key = unit_aliases().get(key, key)
    return "PIECE" if key in PIECE_UNITS else key


def _date(value: date | None) -> date | None:
    # Business Central sends 0001-01-01 for a blank date.
    return None if value is None or value.year == 1 else value


def material_changes(
    order: PurchaseOrderDetail, extraction: Extraction, result: dict[str, Any], *, sku: str, currency: str,
    requested_date: date | None,
) -> dict[str, Any] | None:
    """The changes that need a trade-off decision: less quantity, a higher price or a later date."""
    lines = [line for line in order.lines if line.item_number == sku]
    if not lines:
        return None
    line = lines[0]
    differs = {finding["field"] for finding in result["findings"] if finding["level"] == "differs"}
    values = extraction.values
    planned = _date(line.expected_receipt_date) or _date(order.requested_date) or requested_date
    facts: dict[str, Any] = {
        "po_number": order.number, "ordered_quantity": _number(line.quantity),
        "unit_price": _number(line.unit_cost), "currency": currency,
        "planned_date": planned.isoformat() if planned else None,
    }
    changes = []
    if "quantity" in differs and values["quantity"].value < line.quantity:
        changes.append("partial_quantity")
        facts["confirmed_quantity"] = _number(values["quantity"].value)
    if "unit_price" in differs:
        unit_price = values["unit_price"].value / values["unit_price"].per
        if unit_price > line.unit_cost + PRICE_TOLERANCE:
            changes.append("price_hike")
            facts["confirmed_unit_price"] = _number(round(unit_price, 5))
    later = next((name for name in ("delivery_date", "shipping_date") if name in differs), None)
    if later:
        changes.append("later_date")
        # A shipping date is the earliest the goods could arrive.
        facts["confirmed_date"] = values[later].value.isoformat()
        facts["confirmed_date_is"] = "delivery" if later == "delivery_date" else "shipping"
    return {**facts, "changes": changes} if changes else None


def compare(
    order: PurchaseOrderDetail, extraction: Extraction, *, sku: str, currency: str,
    requested_date: date | None,
) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []

    def add(field: str, level: str, message: str, ordered: str | None = None, confirmed: str | None = None) -> None:
        item = extraction.values.get(field)
        if field in extraction.unverified:
            # "Not found" would be wrong: the supplier may well have stated it.
            message = f"The {LABELS[field]} could not be verified against the text. Compare it by hand."
            reported.add(field)
        findings.append({
            "field": field, "level": level, "message": message, "ordered": ordered, "confirmed": confirmed,
            "quote": item.quote if item else None,
        })

    reported: set[str] = set()

    lines = [line for line in order.lines if line.item_number == sku]
    values = extraction.values
    if order.status != "Draft":
        add("order", "check", f"The order is no longer a draft in Business Central (status {order.status}).")
    if len(order.lines) != 1 or len(lines) != 1:
        add("order", "check", "The order has other or repeated item lines; only the proposed item is compared.")
    if not extraction.item_found:
        add("item", "check", f"The document does not clearly confirm item {sku}. Compare it by hand.")

    if not lines:
        add("item", "differs", f"Item {sku} is no longer on the order.", ordered=sku)
    elif extraction.item_found:
        line = lines[0]
        if (stated := values.get("po_number")) and stated.value.strip().upper() != order.number.upper():
            add("po_number", "check", "The confirmation refers to a different order number.",
                order.number, stated.value)

        quantity = values.get("quantity")
        if quantity is None:
            add("quantity", "check", "No confirmed quantity was found.", _number(line.quantity))
        else:
            level, message = ("ok", "Quantity matches.") if quantity.value == line.quantity else (
                "differs", "The confirmed quantity differs from the order.")
            add("quantity", level, message, _number(line.quantity), _number(quantity.value))

        stated_currency = values.get("currency")
        other_currency = stated_currency is not None and stated_currency.value.upper() != currency
        if other_currency:
            add("currency", "differs", "The currency differs from the order.", currency, stated_currency.value.upper())
        price = values.get("unit_price")
        ordered_price = _money(currency, line.unit_cost)
        if price is None:
            add("unit_price", "check", "No confirmed price was found.", ordered_price)
        elif other_currency:
            add("unit_price", "check", "Prices in different currencies are not compared.", ordered_price,
                f"{_money(stated_currency.value.upper(), price.value)} per {_number(price.per)}")
        else:
            unit_price = price.value / price.per
            confirmed = _money(currency, round(unit_price, 5))
            if abs(unit_price - line.unit_cost) <= PRICE_TOLERANCE:
                add("unit_price", "ok", "Price matches.", ordered_price, confirmed)
            else:
                direction = "higher" if unit_price > line.unit_cost else "lower"
                percent = f" by {abs(unit_price / line.unit_cost - 1) * 100:.1f}%" if line.unit_cost else ""
                add("unit_price", "differs", f"The price is {direction}{percent}.", ordered_price, confirmed)

        if (unit := values.get("unit_of_measure")) and _unit(unit.value) != _unit(line.unit_of_measure or ""):
            add("unit_of_measure", "check", "The unit is stated differently; check quantity and price per unit.",
                line.unit_of_measure, unit.value)
        if (minimum := values.get("minimum_order_quantity")) and minimum.value > line.quantity:
            add("minimum_order_quantity", "differs", "The minimum order quantity exceeds the ordered quantity.",
                _number(line.quantity), _number(minimum.value))

        planned = _date(line.expected_receipt_date) or _date(order.requested_date) or requested_date
        wanted = _date(order.requested_date) or requested_date or planned
        delivery, shipping = values.get("delivery_date"), values.get("shipping_date")
        for field, item in (("delivery_date", delivery), ("shipping_date", shipping)):
            if item and ambiguous_date(item.quote):
                add(field, "check", "The date format is ambiguous (day/month or month/day).",
                    confirmed=item.value.isoformat())
        if delivery and planned:
            days = (delivery.value - planned).days
            if days > 0:
                add("delivery_date", "differs", f"Delivery is {days} day(s) later than planned.",
                    planned.isoformat(), delivery.value.isoformat())
            elif wanted and delivery.value < wanted:
                add("delivery_date", "check", "Delivery is earlier than requested.",
                    wanted.isoformat(), delivery.value.isoformat())
            else:
                add("delivery_date", "ok", "Delivery date is in time.", planned.isoformat(), delivery.value.isoformat())
        elif shipping and planned and shipping.value >= planned:
            add("shipping_date", "differs", "Goods ship on or after the planned receipt date, so they arrive late.",
                planned.isoformat(), shipping.value.isoformat())
        else:
            add("delivery_date", "check",
                "Only a shipping date is stated; add the transit time." if shipping else "No delivery date was found.",
                planned.isoformat() if planned else None, shipping.value.isoformat() if shipping else None)

    for name in extraction.unverified:
        if name not in reported:
            add(name, "check", "")
    for term in extraction.other_terms:
        findings.append({
            "field": "other_terms", "level": "check", "message": "Additional term in the confirmation.",
            "ordered": None, "confirmed": None, "quote": term,
        })
    levels = {finding["level"] for finding in findings}
    verdict = "differs" if "differs" in levels else "check" if "check" in levels else "matches"
    return {"verdict": verdict, "order_number": order.number, "item_number": sku, "findings": findings}
