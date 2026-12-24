"""Answer a planner's supply risk question from saved Business Central data, reports and lessons.

Code writes every fact. A risk is shown only if it rests on those facts, and the model's wording
only if each number in it appears in them. Nothing is created, changed or ordered.
"""

import re
from collections.abc import Iterable
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from agents.document_reading import numbers
from agents.llm import feature_on, llm_configured
from agents.orchestrator.question import RiskAnswer, Understood, assess, understand
from src.data_quality.allocation_validation import latest_snapshot, max_age
from src.data_quality.manifests import ManifestScope
from src.demand_inventory.delay_impact import ItemImpact, delay_impacts
from src.demand_inventory.projection import project_item
from src.integrations.business_central_reader import OpenPurchaseOrders
from src.netting import dated
from src.orchestrator.exception_options import OptionDataError, expected_receipts, order_position
from src.planning import PlanningItem, merged_items
from src.policy_memory.lessons import relevant_lessons

MAX_ITEMS = 5
MAX_LINES = 5
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_LEVELS = {"high": 0, "medium": 1, "low": 2}
_CODE = re.compile(r"[\w-]*\d[\w-]*")
_CODE_PREFIX = re.compile(r"^(?:item|vendor|supplier)-", re.IGNORECASE)
_ALL_ITEMS = re.compile(r"\b(?:items|products)\b", re.IGNORECASE)
_ONE_VENDOR = re.compile(r"\b(?:from|vendor|supplier)\b", re.IGNORECASE)


def enabled() -> bool:
    return feature_on("SUPERVISOR_QUESTIONS_ENABLED")


def _reply(status: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"status": status, "message": message, "risks": [], "facts": [], "not_checked": [], **extra}


def _units(value: Decimal) -> str:
    return f"{value.normalize():f}"


def _stated(question: str, items: Iterable[str], vendors: Iterable[str]) -> Understood | None:
    """The item and vendor when their numbers settle it; None leaves finding them to the model."""
    codes = {_CODE_PREFIX.sub("", code).casefold() for code in _CODE.findall(question)}
    skus = [sku for sku in items if sku.casefold() in codes]
    sellers = [vendor for vendor in vendors if vendor.casefold() in codes]
    # An unknown number, or more than one item or vendor, needs reading.
    if not codes or len(skus) + len(sellers) != len(codes) or len(skus) > 1 or len(sellers) > 1:
        return None
    # So does an item or vendor that may be meant by name.
    if (not skus and not _ALL_ITEMS.search(question)) or (not sellers and _ONE_VENDOR.search(question)):
        return None
    return Understood(topic="supply_risk", item_number=next(iter(skus), None), vendor_number=next(iter(sellers), None))


def _offers(sku: str, unit: str, item: PlanningItem | None, asked: str | None, listed: bool) -> list[tuple[str, str]]:
    facts = []
    for vendor in item.vendors if item else []:
        terms = f"at {item.currency} {vendor.unit_cost:.2f} per {unit}, lead time {vendor.lead_time_days} days, " \
                f"minimum order {vendor.min_order_quantity}"
        if vendor.delivery_cost:
            terms += f", delivery cost {item.currency} {vendor.delivery_cost:.2f}"
        if vendor.max_order_quantity:
            terms += f", at most {vendor.max_order_quantity} per order"
        by = f" by {vendor.shipping_mode}" if vendor.shipping_mode else ""
        usual = "" if vendor.alternative else " This is the item's usual vendor."
        facts.append((
            f"offer:{sku}:{vendor.vendor_id}:{len(facts)}",
            f"Vendor {vendor.vendor_id} supplies {sku}{by} {terms}.{usual}",
        ))
    if item and len({vendor.vendor_id for vendor in item.vendors}) == 1:
        facts.append((f"single:{sku}", f"{sku} has only one vendor with a price set up."))
    if asked and item and all(vendor.vendor_id != asked for vendor in item.vendors):
        why = "has no current purchase price" if listed else "is not in its Vendor Catalog with a current price"
        facts.append((f"not-offered:{sku}:{asked}", f"Vendor {asked} cannot be compared for {sku}: it {why}."))
    return facts


def _item_facts(
    sku: str, snapshot: OpenPurchaseOrders, item: PlanningItem | None, impact: ItemImpact | None,
    asked: str | None, today: date,
) -> list[tuple[str, str]]:
    demand = snapshot.demand
    listed = any(entry.item_number == sku and entry.vendor_number == asked for entry in demand.item_vendors)
    stock = next((row for row in demand.items if row.number == sku), None)
    unit = (stock.base_unit if stock else None) or "units"
    try:
        position = order_position(sku, snapshot, item, today)
    except OptionDataError as error:
        return [(f"data:{sku}", f"Stock of {sku} cannot be assessed: {error}"), *_offers(sku, unit, item, asked, listed)]
    name = f" ({stock.display_name})" if stock.display_name else ""
    planned = f", safety stock {item.safety_stock}, reorder point {item.reorder_point}" if item else ""
    facts = [(f"stock:{sku}", f"{sku}{name}: {_units(position.on_hand)} {unit} on hand{planned}.")]

    orders = [line for line in position.demand if line.quantity > 0]
    if orders:
        overdue = [
            sale for sale in position.sales
            if sale.quantity > sale.shipped_quantity and (due := dated(sale.shipment_date)) and due < today
        ]
        late = f" {len(overdue)} order line(s) were due before today and are still open." if overdue else ""
        facts.append((
            f"demand:{sku}",
            f"Open sales orders need {_units(sum(line.quantity for line in orders))} {unit} of {sku}; "
            f"the earliest is due {orders[0].due.isoformat()}.{late}",
        ))

    projection = project_item(
        demand, stock, item, expected_receipts(position, impact, today), position.demand, today=today,
    )
    stockout = projection["stockout_from"]
    if stockout:
        outlook = f"Without a new order, stock of {sku} is used up on {stockout}."
    elif projection["below_safety_from"]:
        outlook = f"Without a new order, stock of {sku} falls below safety stock on {projection['below_safety_from']}."
    else:
        outlook = f"Stock of {sku} stays at or above safety stock for {projection['horizon_days']} days."
    facts.append((f"outlook:{sku}", outlook))

    drafts = {line.order_number for line in demand.unreleased_receipts}
    for number, line in position.receipts[:MAX_LINES]:
        open_quantity = line.quantity - line.received_quantity
        if open_quantity <= 0:
            continue
        due = dated(line.expected_receipt_date)
        when = "with no expected date" if due is None else f"expected {due.isoformat()}"
        passed = " That date has passed." if due and due < today else ""
        kind = "Draft purchase order" if number in drafts else "Purchase order"
        # Line numbers stay out of the ids: they look like vendor numbers.
        facts.append((
            f"po:{sku}:{len(facts)}",
            f"{kind} {number}: {_units(open_quantity)} {unit} of {sku} {when}.{passed} Its vendor is not recorded here.",
        ))

    for late in (impact.late_lines if impact else [])[:MAX_LINES]:
        facts.append((
            f"delay:{sku}:{len(facts)}",
            f"Tracking shows purchase order {late.po_number} late: expected {late.expected_date.isoformat()}, "
            f"now {late.revised_date.isoformat()}.",
        ))

    facts += _offers(sku, unit, item, asked, listed)
    for index, vendor in enumerate(item.vendors if item else []):
        if asked and vendor.vendor_id != asked:
            continue
        arrives = today + timedelta(days=vendor.lead_time_days)
        if stockout:
            gap = (arrives - date.fromisoformat(stockout)).days
            against = f"{gap} days after stock is used up" if gap > 0 else "before stock is used up"
        else:
            against = "while stock is still there"
        facts.append((
            f"timing:{sku}:{vendor.vendor_id}:{index}",
            f"Ordered today, vendor {vendor.vendor_id} would deliver {sku} on {arrives.isoformat()}, {against}.",
        ))
    return facts


def _report_facts(context: dict[str, Any], skus: list[str], vendor: str | None) -> list[tuple[str, str]]:
    facts = []
    for report in context.get("reports", []):
        tags = [f"vendor {vendor}"] if vendor and vendor in (report.get("vendor_numbers") or []) else []
        tags += [f"item {sku}" for sku in skus if sku in (report.get("item_numbers") or [])]
        quotes = [row.get("evidence_quote") for row in report.get("candidates", []) if row.get("evidence_quote")]
        if not tags or not quotes or report.get("status") == "stale":
            continue
        facts.append((
            f"report:{report['id']}",
            f"Report from {report.get('source')} (tagged {', '.join(tags)}, not verified): " + " | ".join(quotes),
        ))
    return facts


def _checked(answer: RiskAnswer, facts: dict[str, str], question: str) -> tuple[str, list[dict[str, Any]]]:
    """Keep risks that rest on known facts; drop wording that states a number those facts do not."""
    def grounded(text: str, sources: list[str]) -> bool:
        known = numbers(" ".join([question, *(facts[source] for source in sources)]))
        return all(numbers(token) & known for token in _NUMBER.findall(text))

    risks = []
    for risk in sorted(answer.risks, key=lambda risk: _LEVELS[risk.level]):
        sources = [source for source in dict.fromkeys(risk.evidence) if source in facts]
        if not sources:
            continue
        risks.append({
            "level": risk.level,
            "title": risk.title if grounded(risk.title, sources) else "See the facts below",
            "detail": risk.detail if grounded(risk.detail, sources) else "",
            "sources": sources,
        })
    summary = answer.summary if grounded(answer.summary, list(facts)) else (
        "The summary used figures that are not in the facts, so it is left out. See the risks below."
    )
    return summary, risks


def answer_question(
    db: Session, scope: ManifestScope, question: str, context: dict[str, Any], *, now: datetime | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    if not enabled() or not llm_configured():
        return _reply("unavailable", "Questions need a model service and SUPERVISOR_QUESTIONS_ENABLED.")
    saved = latest_snapshot(db, scope)
    if saved is None:
        return _reply("unavailable", "No Business Central data is saved yet. Load open PO lines first.")
    fetched = saved.fetched_at if saved.fetched_at.tzinfo else saved.fetched_at.replace(tzinfo=timezone.utc)
    if now - fetched > max_age():
        return _reply("unavailable", "The Business Central data is out of date. Load open PO lines again.")
    snapshot = OpenPurchaseOrders.model_validate(saved.snapshot)
    if snapshot.demand is None:
        return _reply("unavailable", snapshot.demand_error or "The saved data has no stock or sales figures.")

    items = merged_items(snapshot.demand)
    names = {row.number: row.display_name for row in snapshot.demand.items}
    names.update({sku: names.get(sku) for sku in items})
    vendors = sorted(
        {vendor.vendor_id for item in items.values() for vendor in item.vendors}
        | {entry.vendor_number for entry in snapshot.demand.item_vendors}
    )
    understood = _stated(question, names, vendors) or understand(
        question, [{"number": sku, "name": name} for sku, name in names.items()], vendors,
    )
    if understood is None:
        return _reply("unavailable", "The model request failed. Try again.")
    if understood.topic != "supply_risk":
        return _reply("clarify", "I can answer questions about supply risk, for example: "
                                 "What are the risks in ordering item 1936-S from vendor 10000?")
    sku = understood.item_number if understood.item_number in names else None
    vendor = understood.vendor_number if understood.vendor_number in vendors else None
    if understood.item_text and not sku:
        return _reply("clarify", f"I don't know an item called “{understood.item_text}”. "
                                 f"Known item numbers include {', '.join(sorted(names)[:10])}.")
    if understood.vendor_text and not vendor:
        return _reply("clarify", f"I don't know a vendor called “{understood.vendor_text}”. "
                                 f"Known vendor numbers include {', '.join(vendors[:10])}.")
    if not sku and not vendor:
        return _reply("clarify", "Which item or vendor do you mean? Use its Business Central number.")

    skus = [sku] if sku else [
        number for number, item in items.items() if any(v.vendor_id == vendor for v in item.vendors)
    ][:MAX_ITEMS]
    if not skus:
        return _reply("clarify", f"Vendor {vendor} has no priced item set up. Name an item too.", vendor=vendor)

    impacts = {impact.item_number: impact for impact in delay_impacts(db, scope, context, now=now).items}
    found: list[tuple[str, str]] = []
    for number in skus:
        found += _item_facts(number, snapshot, items.get(number), impacts.get(number), vendor, now.date())
    reports = _report_facts(context, skus, vendor)
    lessons = {
        lesson["id"]: lesson["statement"]
        for number in skus
        for lesson in relevant_lessons(db, number, [vendor] if vendor else
                                       [v.vendor_id for v in items[number].vendors] if number in items else [])
    }
    found += reports
    found += [(f"lesson:{key}", f"From past approver decisions: {text}") for key, text in lessons.items()]
    facts = dict(found)

    not_checked = [
        "Weather at the vendor or your warehouse.",
        "Carrier tracking, beyond shipments already in verified manifests.",
        "Google Trends demand signals.",
        "The vendor's name and address, and which vendor each open purchase order is with.",
    ]
    if not reports:
        not_checked.append("No current report is tagged with this item or vendor.")
    answer = assess(question, [{"id": key, "text": text} for key, text in facts.items()])
    extra = {
        "item": sku, "vendor": vendor, "snapshot_fetched_at": fetched.isoformat(), "not_checked": not_checked,
        "facts": [{"id": key, "text": text} for key, text in facts.items()],
    }
    if answer is None:
        return _reply("unavailable", "The model request failed. The facts found are listed below.", **extra)
    summary, risks = _checked(answer, facts, question)
    return _reply("answered", summary, **{**extra, "risks": risks})
