import json
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

import agents.procurement_vendor.negotiation as agent
import agents.procurement_vendor.split_offer as split_offer
import src.procurement_vendor.negotiation as negotiation
import src.policy_memory.lessons as policy_memory
import test_allocation_validation as allocation_tests
from agents.tools.business_central import BusinessCentralClient, BusinessCentralConfig
from src.integrations.business_central_reader import PurchaseOrderDetail
from src.integrations.graph_mail import GraphMailClient, InboundMessage, MailConfig
from src.models import (
    Approval, BusinessCentralOrderSnapshot, NegotiationCase, PolicyLesson, PurchaseOrderDispatch,
    PurchaseOrderDispatchAttempt,
)
from test_allocation_validation import COMPANY, TENANT

api = allocation_tests.api
NOW = datetime(2027, 3, 10, 9, tzinfo=timezone.utc)  # a Wednesday
ORDER = "44444444-4444-4444-4444-444444444444"
REPLY = (
    "We can ship 300 units on Tuesday at the quoted price, but the remaining 200 units won't ship until "
    "next month unless you accept a 6% air-freight surcharge."
)
ANSWER = {
    "batches": [
        {"quantity": 300, "quantity_quote": "ship 300 units", "relative": "tuesday", "date_quote": "on Tuesday"},
        {"quantity": 200, "quantity_quote": "remaining 200 units", "relative": "next_month",
         "date_quote": "until next month"},
    ],
    "surcharge_percent": {"value": 6, "quote": "6% air-freight surcharge"},
    "questions": ["When would the surcharged units ship?"],
}


@pytest.fixture
def orders(api, monkeypatch):
    """A draft of 500 units expected on 18 March, with 450 of them sold before April."""
    client, sessions = api
    monkeypatch.setattr(negotiation, "llm_configured", lambda: True)
    monkeypatch.setattr(split_offer, "complete", lambda messages, model: json.dumps(ANSWER))

    def create(**kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(
            {"recommended": "A", "rationale": "Keeps SO-2 on time.", "questions": []})))])

    monkeypatch.setattr(agent, "llm_client", lambda: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    payload = {
        "sku": "SKU-1", "selected_vendor_id": "V1", "reorder_quantity": 500, "unit_cost": 5.0,
        "cost_currency": "EUR", "unit_of_measure": "PCS",
    }
    sale = {"line_no": 1, "item_number": "SKU-1", "item_variant_id": None, "location_id": None,
            "unit_of_measure": "PCS", "shipped_quantity": "0"}
    snapshot = {
        "company_id": COMPANY, "fetched_at": NOW.isoformat(), "orders": [], "demand": {
            "items": [{"number": "SKU-1", "inventory": "0", "base_unit": "PCS"}],
            "sales_lines": [
                {**sale, "order_number": name, "sequence": 10000, "quantity": str(quantity), "shipment_date": due}
                for name, quantity, due in (
                    ("SO-1", 250, "2027-03-22"), ("SO-2", 200, "2027-03-30"), ("SO-3", 50, "2027-04-20"))
            ],
        },
    }
    with sessions() as db:
        approval = Approval(title="t", summary="s", status="approved", payload=payload)
        db.add(approval)
        db.flush()
        db.add(PurchaseOrderDispatch(
            approval_id=approval.id, reference=f"IM-{approval.id}", status="created", approved_by="a",
            approved_payload=payload,
        ))
        db.add(PurchaseOrderDispatchAttempt(
            approval_id=approval.id, started_by="a", outcome="created", erp_order_id=ORDER,
            erp_order_number="PO-7",
        ))
        db.add(BusinessCentralOrderSnapshot(
            tenant_id=TENANT, environment="Sandbox", company_id=COMPANY, fetched_at=NOW - timedelta(minutes=5),
            snapshot=snapshot,
        ))
        db.commit()
        return client, sessions, approval.id


@contextmanager
def _reader():
    order = PurchaseOrderDetail(number="PO-7", status="Draft", vendor_number="V1", currency_code="EUR", lines=[{
        "lineObjectNumber": "SKU-1", "quantity": 500, "directUnitCost": 5, "expectedReceiptDate": "2027-03-18",
    }])
    yield SimpleNamespace(read_purchase_order=lambda _: order, read_vendor_email=lambda _: "orders@vendor.example")


def _mail(message_id, sender="sales@vendor.example", subject="Re: PO-7", at=NOW):
    return InboundMessage(message_id=message_id, sender=sender, subject=subject, text=REPLY, received_at=at)


def _triage(sessions, *messages):
    with sessions() as db, _reader() as client:
        return negotiation.triage(db, list(messages), client.read_vendor_email, own_address="buy@retail.example")


def _analyzed(sessions):
    _triage(sessions, _mail("<1>"))
    assert negotiation.analyze_received(sessions, open_reader=_reader, now=NOW) == 1
    with sessions() as db:
        return db.scalar(select(NegotiationCase))


def test_only_replies_about_an_open_draft_from_its_vendor_are_analysed(orders):
    _, sessions, _ = orders
    added = _triage(
        sessions,
        _mail("<own>", sender="buy@retail.example"),
        _mail("<other-order>", subject="Re: PO-70"),
        _mail("<1>"),
        _mail("<spoof>", sender="sales@evil.example", at=NOW + timedelta(minutes=1)),
        _mail("<2>", at=NOW + timedelta(minutes=2)),
    )
    assert added == 3 and _triage(sessions, _mail("<2>")) == 0

    with sessions() as db:
        rows = db.scalars(select(NegotiationCase).order_by(NegotiationCase.round)).all()
    # A doubtful sender is shown but takes nothing away; a newer verified reply replaces older ones.
    assert [(row.message_id, row.status) for row in rows] == [
        ("<1>", "superseded"), ("<spoof>", "superseded"), ("<2>", "received"),
    ]
    assert "sender does not match" in rows[1].error


def test_a_split_offer_is_simulated_and_answered_with_two_costed_counters(orders):
    _, sessions, _ = orders

    case = _analyzed(sessions)

    assert (case.status, case.recommendation["recommended"], case.recommendation["source"]) == (
        "awaiting_approval", "A", "llm",
    )
    assert [(batch["quantity"], batch["when"]) for batch in case.offer["batches"]] == [
        ("300", "2027-03-16"), ("200", "2027-04-01"),
    ]
    offer, expedited = case.simulation["scenarios"]
    assert [(row["order_number"], row["units"], row["days_late"]) for row in offer["breaks"]] == [("SO-2", "150", 5)]
    assert expedited["breaks"] == []
    a, b = case.options
    # Only the 150 units SO-2 needs go by air; the other 50 ship as offered.
    assert [(line["quantity"], line["unit_price"], line["expected_date"]) for line in a["lines"]] == [
        ("300", "5", "2027-03-19"), ("150", "5.3", "2027-03-19"), ("50", "5", "2027-04-04"),
    ]
    assert (a["cost_change"], a["units_late"]) == (45.0, 0.0)
    assert "applies only to the 150 units" in a["email"]["body"]
    assert b["title"] == "Counter: everything by 30 March 2027 without a surcharge"
    assert (b["cost_change"], b["units_late"]) == (0.0, 150.0)
    assert "We cannot accept the 6% surcharge." in b["email"]["body"]
    # The email asks for the earlier date, while the draft keeps the supplier's until they agree.
    assert "200 units, delivery by 30 March 2027" in b["email"]["body"] and "April" not in b["email"]["body"]
    assert b["lines"][1]["expected_date"] == "2027-04-04"


def test_a_figure_that_is_not_in_the_email_leaves_it_for_a_person(orders, monkeypatch):
    _, sessions, _ = orders
    wrong = json.loads(json.dumps(ANSWER))
    wrong["batches"][0]["quantity"] = 350
    monkeypatch.setattr(split_offer, "complete", lambda messages, model: json.dumps(wrong))

    case = _analyzed(sessions)

    assert case.status == "needs_review" and case.options is None
    assert "could not be verified" in case.error


class _BC:
    """The draft order's lines, as Business Central's API would serve and change them."""

    def __init__(self, quantity=500):
        self.lines = [
            {"id": "11111111-1111-4111-8111-111111111111", "lineType": "Comment", "quantity": 0},
            {"id": "22222222-2222-4222-8222-222222222222", "lineType": "Item", "lineObjectNumber": "SKU-1",
             "quantity": quantity, "directUnitCost": 5, "expectedReceiptDate": "2027-03-18",
             "unitOfMeasureCode": "PCS", "@odata.etag": "e1"},
        ]
        self.writes = []

    def client(self, approval_id):
        self.lines[0]["description"] = f"IM-{approval_id}"

        def handle(request):
            if "oauth2" in request.url.path:
                return httpx.Response(200, json={"access_token": "t"})
            path = request.url.path
            if request.method == "GET" and path.endswith("/purchaseOrderLines"):
                return httpx.Response(200, json={"value": self.lines})
            if request.method == "GET":
                return httpx.Response(200, json={"status": "Draft", "vendorNumber": "V1"})
            body = json.loads(request.content)
            self.writes.append((request.method, body))
            if request.method == "PATCH":
                assert request.headers["If-Match"] == "e1"
                self.lines[1].update(body)
            else:
                self.lines.append({"id": f"3333333{len(self.lines)}-3333-4333-8333-333333333333", **body})
            return httpx.Response(200, json={})

        config = BusinessCentralConfig(
            tenant_id=TENANT, client_id="c", client_secret="s", company_id=COMPANY, environment="Sandbox",
            writes_enabled=True,
        )
        return BusinessCentralClient(config, transport=httpx.MockTransport(handle))


def _execute(sessions, case, bc, sent, option="A", body=None):
    @contextmanager
    def mail():
        yield SimpleNamespace(send=lambda to, subject, text: sent.append((to, subject, text)))

    with sessions() as db:
        return negotiation.execute(
            db, case.id, option, case.version, body, "approver",
            open_writer=lambda: bc.client(case.approval_id), open_mail=mail,
        )


def test_one_click_changes_the_draft_and_sends_the_approved_email(orders, monkeypatch):
    _, sessions, _ = orders
    monkeypatch.setenv("NEGOTIATION_SEND_ENABLED", "true")
    monkeypatch.setenv("POLICY_MEMORY_ENABLED", "true")
    monkeypatch.setattr(policy_memory, "llm_configured", lambda: False)
    case, bc, sent = _analyzed(sessions), _BC(), []

    done = _execute(sessions, case, bc, sent, body="Edited by the approver.")

    assert (done.status, done.execution["email"], done.body) == ("executed", "sent", None)
    assert sent == [("orders@vendor.example", "Re: PO-7", "Edited by the approver.")]
    assert [method for method, _ in bc.writes] == ["PATCH", "POST", "POST"]
    assert bc.writes[1][1] == {
        "lineType": "Item", "lineObjectNumber": "SKU-1", "quantity": 150.0, "directUnitCost": 5.3,
        "expectedReceiptDate": "2027-03-19", "unitOfMeasureCode": "PCS",
    }
    with pytest.raises(Exception, match="handled or replaced"):
        _execute(sessions, case, bc, sent)

    # The changes came from the supplier, so they are not learned as the approver's preferences.
    released = PurchaseOrderDetail(number="PO-7", status="Open", vendor_number="V1", currency_code="EUR", lines=[
        {"lineObjectNumber": "SKU-1", "quantity": line["quantity"], "directUnitCost": line["unit_price"],
         "expectedReceiptDate": line["expected_date"]}
        for line in done.options[0]["lines"]
    ])
    with sessions() as db:
        policy_memory.watch_drafts(db, lambda _: released)
    policy_memory.analyze_queued(sessions)
    with sessions() as db:
        assert [lesson.category for lesson in db.scalars(select(PolicyLesson))] == ["delivery_delay"]


def test_a_draft_edited_meanwhile_is_left_alone_and_analysed_again(orders):
    _, sessions, _ = orders
    case, sent = _analyzed(sessions), []
    bc = _BC(quantity=400)

    with pytest.raises(Exception, match="changed in Business Central"):
        _execute(sessions, case, bc, sent)

    assert bc.writes == [] and sent == []
    with sessions() as db:
        assert db.get(NegotiationCase, case.id).status == "received"


def test_executing_through_the_api_needs_authentication(orders):
    client, sessions, _ = orders
    case = _analyzed(sessions)

    response = client.post(f"/api/negotiations/{case.id}/execute", json={"option": "A", "version": case.version})

    assert response.status_code == 503 and "authentication" in response.json()["detail"]
    [listed] = client.get("/api/negotiations").json()["cases"]
    assert listed["status"] == "awaiting_approval"


def test_graph_reads_only_the_new_part_of_replies_and_sends_to_one_address():
    sent = []

    def handle(request):
        if "oauth2" in request.url.path:
            return httpx.Response(200, json={"access_token": "t"})
        if request.method == "POST":
            sent.append(json.loads(request.content)["message"])
            return httpx.Response(202)
        assert request.headers["Prefer"] == 'outlook.body-content-type="text"'
        return httpx.Response(200, json={"value": [{
            "internetMessageId": "<a@b>", "subject": "Re: PO-7", "receivedDateTime": "2027-03-10T09:00:00Z",
            "from": {"emailAddress": {"address": "Sales@Vendor.example"}},
            "uniqueBody": {"content": "We can ship."}, "body": {"content": "We can ship.\n> We ordered 500."},
        }]})

    config = MailConfig(mailbox="buy@retail.example", tenant_id=TENANT, client_id="c", client_secret="s")
    with GraphMailClient(config, transport=httpx.MockTransport(handle)) as mail:
        [message] = mail.received_since(NOW)
        mail.send("orders@vendor.example", "Re: PO-7", "Hello")

    assert (message.sender, message.text) == ("sales@vendor.example", "We can ship.")
    assert sent[0]["toRecipients"] == [{"emailAddress": {"address": "orders@vendor.example"}}]


@pytest.mark.parametrize("word,received,expected", [
    ("tuesday", date(2027, 3, 16), date(2027, 3, 23)),  # said on a Tuesday, it means next week
    ("next_week", date(2027, 3, 10), date(2027, 3, 15)),
    ("next_month", date(2026, 12, 24), date(2027, 1, 1)),
])
def test_relative_dates_are_resolved_by_code(word, received, expected):
    assert split_offer.resolve_relative(word, received) == expected


def test_the_vendor_domain_is_enough_but_free_mail_needs_the_exact_address():
    assert negotiation.sender_matches("anna@vendor.example", "orders@vendor.example")
    assert not negotiation.sender_matches("anna@gmail.com", "orders@gmail.com")
    assert not negotiation.sender_matches("anna@vendor.example", "")
    assert negotiation._names("Re: your PO-7.", "PO-7") and not negotiation._names("PO-7-1", "PO-7")
