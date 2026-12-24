"""Triage supplier replies from the purchasing mailbox and prepare counter-offers for one click.

A reply is linked to a draft order this application created when it names its number or
reference, and is analysed only if it comes from the vendor on that order. The model reads the
offer; code simulates which customer orders each schedule breaks and writes both counters with
their draft line changes. Only an approver's click changes the draft or sends an email.
"""

import asyncio
import hashlib
import json
import logging
import os
import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from fastapi import HTTPException
from openai import OpenAIError
from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from agents.procurement_vendor.negotiation import build_negotiation_graph
from agents.graph.workflow import run_agent_job
from agents.guardrails.deterministic import requires_escalated_review
from agents.llm import llm_configured
from agents.procurement_vendor.split_offer import Offer
from agents.tools.business_central import BusinessCentralClient, BusinessCentralError, DraftChanged
from src.data_quality.allocation_validation import latest_snapshot, max_age
from src.orchestrator.decision_cards import planning_items
from src.orchestrator.exception_options import OptionDataError, order_position, receipts_without, slipping_sales
from src.integrations.business_central_reader import (
    BusinessCentralReadClient, BusinessCentralReadError, OpenPurchaseOrders, PurchaseOrderDetail,
)
from src.integrations.graph_mail import GraphMailClient, InboundMessage, MailError
from src.data_quality.manifests import ManifestScope, manifest_scope_from_env
from src.models import Approval, NegotiationCase, PurchaseOrderDispatch, PurchaseOrderDispatchAttempt
from src.netting import dated
from src.policy_memory.lessons import relevant_lessons

logger = logging.getLogger(__name__)

START_SECONDS = 20
STALE_ANALYSIS = timedelta(minutes=10)
FREE_MAIL = {"gmail.com", "outlook.com", "hotmail.com", "yahoo.com", "gmx.de", "gmx.net", "web.de", "icloud.com"}
# A newer reply replaces these; executing and executed ones are kept.
REPLACEABLE = ("received", "analyzing", "awaiting_approval", "needs_review")
Refresh = Callable[[Session, set[str]], Any]
OpenReader = Callable[[], AbstractContextManager[BusinessCentralReadClient]]


def enabled() -> bool:
    return os.getenv("NEGOTIATION_ENABLED", "").strip().lower() == "true"


def send_enabled() -> bool:
    return os.getenv("NEGOTIATION_SEND_ENABLED", "").strip().lower() == "true"


def _setting(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        return default
    return value if low <= value <= high else default


def transit_days() -> int:
    """Days from a supplier's shipping date until the goods can be received."""
    return _setting("NEGOTIATION_TRANSIT_DAYS", 3, 0, 60)


def poll_seconds() -> int:
    return _setting("NEGOTIATION_POLL_SECONDS", 120, 30, 3600)


def lookback() -> timedelta:
    return timedelta(days=_setting("NEGOTIATION_LOOKBACK_DAYS", 7, 1, 30))


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _number(value: Decimal) -> str:
    return f"{value.normalize():f}"


def _lock(db: Session) -> None:
    if db.get_bind().dialect.name == "postgresql":
        db.execute(select(func.pg_advisory_xact_lock(func.hashtext("negotiation"))))


def _open_orders(db: Session) -> list[tuple[Approval, str, set[str]]]:
    """Draft orders this application created, with the texts a reply may name them by."""
    rows = db.execute(
        select(Approval, PurchaseOrderDispatch, PurchaseOrderDispatchAttempt)
        .join(PurchaseOrderDispatch, PurchaseOrderDispatch.approval_id == Approval.id)
        .join(PurchaseOrderDispatchAttempt, PurchaseOrderDispatchAttempt.approval_id == Approval.id)
        .where(PurchaseOrderDispatch.status == "created")
    ).all()
    found = []
    for approval, dispatch, attempt in rows:
        payload = dispatch.approved_payload
        if payload.get("sandbox_test") or not attempt.erp_order_number:
            continue
        names = {attempt.erp_order_number, dispatch.reference, (payload.get("po_draft") or {}).get("po_reference")}
        found.append((approval, attempt.erp_order_number, {name for name in names if name}))
    return found


def _names(text: str, name: str) -> bool:
    # The whole number: PO-10 must not match PO-100.
    return re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text, re.IGNORECASE) is not None


def sender_matches(sender: str, vendor_email: str) -> bool:
    """The vendor's own address, or another one at the same company domain."""
    if not vendor_email:
        return False
    sender, vendor_email = sender.lower(), vendor_email.lower()
    domain = vendor_email.rpartition("@")[2]
    return sender == vendor_email or (domain not in FREE_MAIL and sender.rpartition("@")[2] == domain)


def triage(
    db: Session, messages: list[InboundMessage], vendor_email_of: Callable[[str], str], *,
    own_address: str = "",
) -> int:
    """Open a case for each new reply about one of our draft orders. Other mail is not stored."""
    _lock(db)
    orders = _open_orders(db)
    added = 0
    for message in messages:
        if message.sender == own_address.lower():
            continue
        if db.scalar(select(NegotiationCase.id).where(NegotiationCase.message_id == message.message_id)):
            continue
        text = f"{message.subject}\n{message.text}"
        matches = [order for order in orders if any(_names(text, name) for name in order[2])]
        if not matches:
            continue
        approval, po_number, _ = matches[0]
        vendor_id = approval.dispatch.approved_payload.get("selected_vendor_id") or ""
        vendor_email = vendor_email_of(vendor_id)
        problem = None
        if len(matches) > 1:
            problem = "The email names several open orders; handle it by hand."
        elif not sender_matches(message.sender, vendor_email):
            problem = "The sender does not match the email address on the vendor card. Check before acting."
        for older in db.scalars(select(NegotiationCase).where(
            NegotiationCase.approval_id == approval.id, NegotiationCase.status.in_(REPLACEABLE),
            NegotiationCase.received_at <= message.received_at,
        )):
            # A doubtful email must not take away the options of a verified one.
            if problem is None:
                older.status, older.body = "superseded", None
        previous = db.scalar(
            select(func.count()).select_from(NegotiationCase).where(NegotiationCase.approval_id == approval.id)
        )
        db.add(NegotiationCase(
            approval_id=approval.id, message_id=message.message_id, round=previous + 1,
            status="needs_review" if problem else "received", po_number=po_number, sender=message.sender,
            vendor_email=vendor_email or None, subject=message.subject, received_at=message.received_at,
            body=message.text, error=problem,
        ))
        db.flush()
        added += 1
    db.commit()
    return added


def _baseline(order: PurchaseOrderDetail, sku: str) -> list[dict[str, str]]:
    return [
        {
            "quantity": _number(line.quantity), "unit_cost": _number(line.unit_cost),
            "expected_date": line.expected_receipt_date.isoformat() if line.expected_receipt_date else "",
        }
        for line in order.lines if line.item_number == sku
    ]


def _sales(rows: list) -> list[dict[str, Any]]:
    return [
        {
            "order_number": row.order_number, "line_no": row.line_no, "due_date": row.due.isoformat(),
            "units": _number(row.quantity), "covered_on": row.covered.isoformat() if row.covered else None,
            "days_late": row.days_late,
        }
        for row in rows
    ]


class _Order:
    """The draft as analysed and the item's position, for simulating any schedule."""

    def __init__(
        self, case: NegotiationCase, order: PurchaseOrderDetail, snapshot: OpenPurchaseOrders,
        planning: Any, sku: str, today: date,
    ) -> None:
        lines = [line for line in order.lines if line.item_number == sku]
        if not lines:
            raise OptionDataError("The item is no longer on the order.")
        self.po_number = case.po_number
        self.sku = sku
        self.ordered = sum((line.quantity for line in lines), Decimal(0))
        self.unit_price = lines[0].unit_cost
        self.currency = order.currency_code or os.getenv("BC_LOCAL_CURRENCY", "") or "EUR"
        dates = sorted(day for line in lines if (day := dated(line.expected_receipt_date)))
        self.planned = max(dates[0] if dates else dated(order.requested_date) or today, today)
        self.received = case.received_at.date()
        self.today = today
        self.position = order_position(sku, snapshot, planning, today)
        self.others = receipts_without(self.position, case.po_number, today)
        self.baseline_supply = [*self.others, (self.planned, self.ordered)]

    def arrivals(self, offer: Offer) -> list[tuple[date, Decimal]]:
        """When each shipment can be received, earliest first; an undated one keeps the planned date."""
        found = []
        for batch in offer.batches:
            when = batch.when
            if when is not None and batch.date_is == "shipping":
                when += timedelta(days=transit_days())
            found.append((max(when or self.planned, self.today), batch.quantity))
        return sorted(found)

    def breaks(self, shipments: list[tuple[date, Decimal]]) -> list:
        return slipping_sales(self.position, self.baseline_supply, [*self.others, *shipments])

    def units_late(self, shipments: list[tuple[date, Decimal]]) -> Decimal:
        return sum((row.quantity for row in self.breaks(shipments)), Decimal(0))

    def split(self, arrivals: list[tuple[date, Decimal]]) -> tuple[date, list, list]:
        """When expedited units would arrive, the shipments kept, and those a surcharge would bring forward.

        With one shipment the supplier states no early date, so the planned date is assumed.
        """
        expedite = arrivals[0][0] if len(arrivals) > 1 else self.planned
        return (
            expedite, [row for row in arrivals if row[0] <= expedite], [row for row in arrivals if row[0] > expedite],
        )

    def expedite_needed(self, expedite: date, early: list, late: list) -> int:
        """The fewest late units to bring forward so that as few orders break as if all were."""
        def shipments(moved: int) -> list[tuple[date, Decimal]]:
            return [*early, (expedite, Decimal(moved)), *_after_moving(late, Decimal(moved))]

        low, high = 0, int(sum((quantity for _, quantity in late), Decimal(0)))
        best = self.units_late(shipments(high))
        while low < high:
            middle = (low + high) // 2
            if self.units_late(shipments(middle)) <= best:
                high = middle
            else:
                low = middle + 1
        return low

    def simulate(self, offer: Offer) -> dict[str, Any]:
        arrivals = self.arrivals(offer)
        scenarios = [{
            "name": "Supplier's offer", "arrivals": _shipments(arrivals),
            "breaks": _sales(self.breaks(arrivals)),
        }]
        expedite, early, late = self.split(arrivals)
        if offer.surcharge_percent is not None and late:
            expedited = [*early, (expedite, sum((quantity for _, quantity in late), Decimal(0)))]
            scenarios.append({
                "name": f"Offer with the {_number(offer.surcharge_percent)}% surcharge paid",
                "arrivals": _shipments(expedited), "breaks": _sales(self.breaks(expedited)),
            })
        confirmed = sum((quantity for _, quantity in arrivals), Decimal(0))
        return {
            "ordered": _number(self.ordered), "planned_date": self.planned.isoformat(),
            "unconfirmed": _number(max(self.ordered - confirmed, Decimal(0))), "scenarios": scenarios,
        }

    def draft(self, offer: Offer, simulation: dict[str, Any]) -> list[dict[str, Any]]:
        arrivals = self.arrivals(offer)
        expedite, early, late = self.split(arrivals)
        late_quantity = sum((quantity for _, quantity in late), Decimal(0))
        unconfirmed = Decimal(simulation["unconfirmed"])
        quoted = self.unit_price
        price = offer.unit_price or quoted
        surcharge = offer.surcharge_percent if late else None
        as_offered = [(quantity, price, day) for day, quantity in arrivals]

        moved, lines_a, title_a = Decimal(0), as_offered, "Accept the offer"
        if surcharge is not None:
            moved = Decimal(self.expedite_needed(expedite, early, late))
            premium = (price * (1 + surcharge / 100)).quantize(Decimal("0.0001"), ROUND_HALF_UP)
            if moved:
                lines_a = [(quantity, price, day) for day, quantity in early]
                lines_a.append((moved, premium, expedite))
                lines_a += [(quantity, price, day) for day, quantity in _after_moving(late, moved)]
            title_a = (
                "Accept the split and decline the surcharge" if not moved else
                f"Accept the surcharge for the remaining {_number(late_quantity)} units" if moved == late_quantity
                else f"Expedite only {_number(moved)} units; the rest as offered"
            )

        need_by = min((row.due for row in self.breaks(arrivals)), default=self.planned)
        lines_b = [(quantity, quoted, day) for day, quantity in arrivals]
        if surcharge is not None:
            title_b = f"Counter: everything by {_long(need_by)} without a surcharge"
        elif price != quoted:
            title_b = "Counter: keep the quoted price"
        else:
            title_b = "Counter: ask for the remainder earlier"
        ask_earlier = any(day > need_by for day, _ in arrivals)

        options = []
        for key, title, lines in (("A", title_a, lines_a), ("B", title_b, lines_b)):
            lines = [(quantity, unit, day) for quantity, unit, day in lines if quantity > 0]
            # Units the supplier did not confirm stay on the order, but are not counted as arriving.
            rows = self.breaks([(day, quantity) for quantity, _, day in lines])
            if unconfirmed > 0:
                lines.append((unconfirmed, quoted, self.planned))
            total = sum((quantity * unit for quantity, unit, _ in lines), Decimal(0))
            text = (
                self._accept_email(lines[:-1] if unconfirmed > 0 else lines, surcharge, moved, late_quantity, expedite)
                if key == "A" else
                self._counter_email(lines[:-1] if unconfirmed > 0 else lines, surcharge, price, need_by, ask_earlier)
            )
            if unconfirmed > 0:
                text += f"Please confirm a delivery date for the remaining {_number(unconfirmed)} units.\n"
            options.append({
                "key": key, "title": title,
                "lines": [
                    {"quantity": _number(q), "unit_price": _number(u), "expected_date": day.isoformat()}
                    for q, u, day in lines
                ],
                "total": float(round(total, 2)), "cost_change": float(round(total - self.ordered * quoted, 2)),
                "units_late": float(sum((row.quantity for row in rows), Decimal(0))), "breaks": _sales(rows),
                "over_limit": requires_escalated_review(float(total)),
                "email": {"subject": f"Re: {self.po_number}", "body": self._email(text)},
            })
        return options

    def _schedule(self, lines: list[tuple[Decimal, Decimal, date]]) -> str:
        return "".join(
            f"- {_number(quantity)} units, delivery by {_long(day)}, at {self.currency} {_money(unit)} each\n"
            for quantity, unit, day in lines
        )

    def _email(self, text: str) -> str:
        return (
            f"Dear Sir or Madam,\n\nThank you for your reply on purchase order {self.po_number} "
            f"(item {self.sku}).\n\n{text}\nKind regards,\nPurchasing"
        )

    def _accept_email(
        self, lines: list, surcharge: Decimal | None, moved: Decimal, late: Decimal, expedite: date,
    ) -> str:
        text = f"We accept the following:\n{self._schedule(lines)}\n"
        if surcharge is not None and moved:
            text += (
                f"The {_number(surcharge)}% surcharge applies only to the {_number(moved)} units brought "
                f"forward. Please confirm that they can be delivered by {_long(expedite)}.\n"
            )
        elif surcharge is not None:
            text += (
                f"We will not pay the {_number(surcharge)}% surcharge; please ship the remaining "
                f"{_number(late)} units as you offered.\n"
            )
        return text + "Please confirm these quantities and dates.\n"

    def _counter_email(
        self, lines: list, surcharge: Decimal | None, price: Decimal, need_by: date, ask_earlier: bool,
    ) -> str:
        parts = []
        if surcharge is not None:
            parts.append(f"We cannot accept the {_number(surcharge)}% surcharge.")
        if price != self.unit_price:
            parts.append(
                f"We ordered at {self.currency} {_money(self.unit_price)} per unit and ask you to keep that price."
            )
        if ask_earlier:
            parts.append(f"We need the whole order by {_long(need_by)}. Please confirm whether you can meet that date.")
            # The email states what we ask for; the draft order keeps their dates until they agree.
            lines = [(quantity, unit, min(day, need_by)) for quantity, unit, day in lines]
        text = " ".join(parts or ["Please confirm the schedule below."])
        heading = "Our requested schedule" if ask_earlier else "Our current schedule"
        return f"{text}\n\n{heading}:\n{self._schedule(lines)}\n"


def _after_moving(shipments: list[tuple[date, Decimal]], moved: Decimal) -> list[tuple[date, Decimal]]:
    """What stays in each later shipment when units are brought forward, earliest first."""
    rest = []
    for day, quantity in shipments:
        taken = min(quantity, moved)
        moved -= taken
        if quantity > taken:
            rest.append((day, quantity - taken))
    return rest


def _shipments(arrivals: list[tuple[date, Decimal]]) -> list[dict[str, str]]:
    return [{"arrives": day.isoformat(), "quantity": _number(quantity)} for day, quantity in arrivals]


def _long(day: date) -> str:
    # Unambiguous for suppliers on either side of the Atlantic.
    return f"{day.day} {day:%B %Y}"


def _money(value: Decimal) -> str:
    text = _number(value)
    return text if len(text.partition(".")[2]) > 2 else f"{value:.2f}"


def _version(options: list[dict[str, Any]], baseline: list) -> str:
    return hashlib.sha256(json.dumps([options, baseline], sort_keys=True).encode()).hexdigest()


def _history(db: Session, case: NegotiationCase) -> list[dict[str, Any]]:
    rows = db.scalars(select(NegotiationCase).where(
        NegotiationCase.approval_id == case.approval_id, NegotiationCase.id != case.id,
        NegotiationCase.round < case.round,
    ).order_by(NegotiationCase.round))
    return [
        {"round": row.round, "offer": row.offer, "our_choice": row.executed_option}
        for row in rows
    ][-5:]


def _analyze(
    session_factory: Callable[[], Session], scope: ManifestScope, case_id: str, *,
    open_reader: OpenReader, refresh: Refresh | None, now: datetime,
) -> int:
    with session_factory() as db:
        claimed = db.execute(
            update(NegotiationCase)
            .where(NegotiationCase.id == case_id, NegotiationCase.status == "received")
            .values(status="analyzing", claimed_at=now).execution_options(synchronize_session=False)
        )
        db.commit()
        if claimed.rowcount != 1:
            return 0
        case = db.get(NegotiationCase, case_id)
        approval = db.get(Approval, case.approval_id)
        sku = approval.dispatch.approved_payload["sku"]
        vendor_id = approval.dispatch.approved_payload.get("selected_vendor_id")
        with open_reader() as client:
            order = client.read_purchase_order(approval.dispatch.attempt.erp_order_id)
        if order.status != "Draft":
            case.status, case.error = "needs_review", f"The order is {order.status}, no longer a draft."
            db.commit()
            return 0
        if refresh is not None:
            try:
                refresh(db, {sku})
            except Exception as error:
                logger.warning("Could not refresh Business Central for a negotiation: %s", error)
                db.rollback()
        saved = latest_snapshot(db, scope)
        if saved is None or now - _aware(saved.fetched_at) > max_age():
            case.status, case.error = "received", "Waiting for a current Business Central snapshot."
            db.commit()
            return 0
        try:
            snapshot = OpenPurchaseOrders.model_validate(saved.snapshot)
            if snapshot.demand is None:
                raise OptionDataError("The snapshot has no stock or sales data.")
            planning = planning_items(db, scope)[0].get(sku)
            state_order = _Order(case, order, snapshot, planning, sku, now.date())
        except (OptionDataError, ValidationError) as error:
            case.status, case.error = "needs_review", str(error)[:500]
            db.commit()
            return 0
        if not llm_configured():
            case.status, case.error = "needs_review", "No model service is configured to read the email."
            db.commit()
            return 0
        inputs = {
            "email_text": case.body, "received_on": state_order.received,
            "order": {
                "po_number": case.po_number, "sku": sku, "ordered_quantity": state_order.ordered,
                "unit_price": state_order.unit_price, "currency": state_order.currency,
            },
            "history": _history(db, case),
            "policy_lessons": relevant_lessons(db, sku, [vendor_id]),
        }
        baseline = _baseline(order, sku)
    graph = build_negotiation_graph(state_order.simulate, state_order.draft)
    try:
        result = graph.invoke(inputs)
        failure = result["reason"]
    except (OpenAIError, ValueError) as error:
        logger.warning("Negotiation analysis failed: %s", type(error).__name__)
        result, failure = {}, "The model request failed or returned unusable data."
    with session_factory() as db:
        values = {
            "status": "needs_review" if failure else "awaiting_approval", "error": failure or None,
            "offer": result.get("offer"), "simulation": result.get("simulation"), "options": result.get("options"),
            "recommendation": result.get("recommendation"), "baseline": baseline,
            "version": None if failure else _version(result["options"], baseline),
        }
        saved = db.execute(
            update(NegotiationCase)
            .where(NegotiationCase.id == case_id, NegotiationCase.status == "analyzing")
            .values(**values).execution_options(synchronize_session=False)
        )
        db.commit()
        return saved.rowcount


def analyze_received(
    session_factory: Callable[[], Session], *, open_reader: OpenReader, refresh: Refresh | None = None,
    now: datetime | None = None,
) -> int:
    now = now or datetime.now(timezone.utc)
    scope = manifest_scope_from_env()
    with session_factory() as db:
        db.execute(
            update(NegotiationCase).where(
                NegotiationCase.status == "analyzing", NegotiationCase.claimed_at < now - STALE_ANALYSIS,
            ).values(status="received").execution_options(synchronize_session=False)
        )
        db.commit()
        queued = list(db.scalars(
            select(NegotiationCase.id).where(NegotiationCase.status == "received")
            .order_by(NegotiationCase.received_at)
        ))
    done = 0
    for case_id in queued:
        try:
            done += _analyze(session_factory, scope, case_id, open_reader=open_reader, refresh=refresh, now=now)
        except Exception:
            # Left as analyzing, so it is tried again once the claim is stale.
            logger.exception("Could not analyse negotiation %s", case_id)
    return done


def execute(
    db: Session, case_id: str, option_key: str, version: str, email_body: str | None, user: str, *,
    open_writer: Callable[[], BusinessCentralClient], open_mail: Callable[[], GraphMailClient],
) -> NegotiationCase:
    """Change the draft lines, then send the counter-offer. Never retried automatically."""
    case = db.get(NegotiationCase, case_id)
    if case is None:
        raise HTTPException(status_code=404, detail="Negotiation not found")
    if case.status != "awaiting_approval" or case.version != version:
        raise HTTPException(status_code=409, detail="This reply was handled or replaced. Refresh and review again.")
    option = next((option for option in case.options or [] if option["key"] == option_key), None)
    if option is None:
        raise HTTPException(status_code=422, detail="Unknown option")
    if option["over_limit"]:
        raise HTTPException(status_code=422, detail="The order would exceed the value limit; change it in Business Central.")
    approval = db.get(Approval, case.approval_id)
    dispatch = approval.dispatch
    client = open_writer()
    try:
        claimed = db.execute(
            update(NegotiationCase)
            .where(NegotiationCase.id == case_id, NegotiationCase.status == "awaiting_approval")
            .values(status="executing", executed_option=option_key, executed_by=user,
                    executed_at=datetime.now(timezone.utc))
            .execution_options(synchronize_session=False)
        )
        if claimed.rowcount != 1:
            db.rollback()
            raise HTTPException(status_code=409, detail="This reply is already being handled.")
        db.commit()
        try:
            client.replace_draft_item_lines(
                dispatch.attempt.erp_order_id, reference=dispatch.reference,
                vendor_number=dispatch.approved_payload["selected_vendor_id"],
                item_number=dispatch.approved_payload["sku"], expected=case.baseline, lines=option["lines"],
            )
        except DraftChanged as error:
            db.refresh(case)
            case.status, case.error = "received", None
            db.commit()
            raise HTTPException(
                status_code=409, detail="The draft changed in Business Central. It is being analysed again.",
            ) from error
        except (BusinessCentralError, ValueError, KeyError) as error:
            logger.exception("Could not update the draft order for negotiation %s", case_id)
            db.refresh(case)
            case.status = "needs_review"
            case.error = "The draft update is uncertain. Check the order in Business Central; no email was sent."
            db.commit()
            raise HTTPException(status_code=502, detail=case.error) from error
    finally:
        client.close()

    body = (email_body or "").strip() or option["email"]["body"]
    email_status = "not_sent"
    if send_enabled():
        try:
            with open_mail() as mail:
                mail.send(case.vendor_email, option["email"]["subject"], body)
            email_status = "sent"
        except MailError:
            logger.exception("Could not send the counter-offer for negotiation %s", case_id)
            email_status = "failed"
    db.refresh(case)
    case.status = "executed"
    case.execution = {"draft_updated": True, "email": email_status, "email_body": body}
    case.body = None
    db.commit()
    return case


def dismiss(db: Session, case_id: str, user: str) -> NegotiationCase:
    case = db.get(NegotiationCase, case_id)
    if case is None:
        raise HTTPException(status_code=404, detail="Negotiation not found")
    if case.status not in ("received", "awaiting_approval", "needs_review"):
        raise HTTPException(status_code=409, detail=f"This negotiation is {case.status}")
    case.status, case.body, case.executed_by = "dismissed", None, user
    db.commit()
    return case


def cases(db: Session) -> list[NegotiationCase]:
    rows = db.scalars(select(NegotiationCase).order_by(NegotiationCase.received_at.desc()).limit(100)).all()
    live = [row for row in rows if row.status not in ("executed", "dismissed", "superseded")]
    return live + [row for row in rows if row not in live][:20]


def poll_mailbox(
    session_factory: Callable[[], Session], *, open_reader: OpenReader,
    open_mail: Callable[[], GraphMailClient], now: datetime | None = None,
) -> int:
    now = now or datetime.now(timezone.utc)
    with session_factory() as db:
        if not _open_orders(db):
            return 0
        newest = db.scalar(select(func.max(NegotiationCase.received_at)))
    # A little overlap: message ids already stored are skipped.
    since = max(now - lookback(), _aware(newest) - timedelta(hours=1)) if newest else now - lookback()
    with open_mail() as mail, open_reader() as client, session_factory() as db:
        messages = mail.received_since(since)
        return triage(db, messages, client.read_vendor_email, own_address=mail.config.mailbox)


async def negotiation_loop(
    session_factory: Callable[[], Session], *, open_reader: OpenReader,
    open_mail: Callable[[], GraphMailClient], refresh: Refresh,
) -> None:
    if not enabled():
        return
    await asyncio.sleep(START_SECONDS)
    while True:
        for step in (
            lambda: poll_mailbox(session_factory, open_reader=open_reader, open_mail=open_mail),
            lambda: analyze_received(session_factory, open_reader=open_reader, refresh=refresh),
        ):
            try:
                await asyncio.to_thread(run_agent_job, "procurement_vendor", step)
            except (BusinessCentralReadError, MailError) as error:
                logger.warning("Negotiation step failed: %s", error)
            except Exception:
                logger.exception("Negotiation step failed")
        await asyncio.sleep(poll_seconds())
