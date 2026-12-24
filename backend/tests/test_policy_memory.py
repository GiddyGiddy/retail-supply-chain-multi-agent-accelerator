import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

import agents.policy_memory.policy_critic as critic
import src.policy_memory.lessons as policy_memory
import test_allocation_validation as allocation_tests
import test_replenishment as replenishment_tests
from agents.allocation_sourcing.node import allocate_sourcing
from src.integrations.business_central_reader import (
    BusinessCentralOrderNotFound, BusinessCentralReadClient, BusinessCentralReadConfig, PurchaseOrderDetail,
)
from src.models import (
    Approval, PolicyLesson, PolicyObservation, PurchaseOrderDispatch, PurchaseOrderDispatchAttempt,
    VendorConfirmationCheck,
)
from test_business_central_reader import CLIENT, COMPANY, TENANT

api = allocation_tests.api
planning = replenishment_tests.planning


@pytest.fixture(autouse=True)
def memory_on(monkeypatch):
    monkeypatch.setenv("POLICY_MEMORY_ENABLED", "true")
    monkeypatch.setattr(policy_memory, "llm_configured", lambda: False)


def _payload(sku="SKU-1", vendor="V1", quantity=80):
    return {
        "sku": sku, "selected_vendor_id": vendor, "reorder_quantity": quantity, "unit_cost": 5.0,
        "cost_currency": "EUR", "unit_of_measure": "PCS", "sourcing_strategy": "VENDOR_PO",
        "po_draft": {"requested_delivery_date": "2027-01-08"},
    }


def _dispatched(sessions, payload=None):
    payload = payload or _payload()
    with sessions() as db:
        approval = Approval(title="t", summary="s", status="approved", payload=payload)
        db.add(approval)
        db.flush()
        db.add(PurchaseOrderDispatch(
            approval_id=approval.id, reference=f"IM-{approval.id}", status="created", approved_by="a",
            approved_payload=payload,
        ))
        db.add(PurchaseOrderDispatchAttempt(
            approval_id=approval.id, started_by="a", outcome="created", erp_order_id=approval.id,
        ))
        db.commit()
        return approval.id


def _order(status="Draft", quantity=80, vendor="V1", expected="2027-01-10", unit="PCS"):
    return PurchaseOrderDetail(number="PO-1", status=status, vendor_number=vendor, currency_code="EUR", lines=[{
        "lineObjectNumber": "SKU-1", "quantity": quantity, "directUnitCost": 5, "expectedReceiptDate": expected,
        "unitOfMeasureCode": unit,
    }])


def _watch(sessions, order, now=None):
    def read(_):
        if order is None:
            raise BusinessCentralOrderNotFound("gone")
        return order

    with sessions() as db:
        policy_memory.watch_drafts(db, read, now=now)


def _lessons(sessions):
    with sessions() as db:
        return {lesson.category: lesson for lesson in db.scalars(select(PolicyLesson))}


def test_a_rejection_note_becomes_lessons_that_later_proposals_show(api, planning, monkeypatch):
    client, sessions = api
    monkeypatch.setenv("REPLENISHMENT_REJECTION_COOLDOWN_DAYS", "0")
    monkeypatch.setattr(policy_memory, "llm_configured", lambda: True)
    monkeypatch.setattr(critic, "complete", lambda messages, model: json.dumps({
        "root_cause": "The quantity is above what the buyer wants in stock.",
        "lessons": [
            {"category": "quantity_cap", "value": 50, "quote": "never more than 50"},
            {"category": "delivery_delay", "value": 9, "quote": "never more than 50"},  # 9 is not stated
            {"category": "vendor_change", "value": "V2", "quote": "use V2"},           # not in the note
        ],
    }))
    replenishment_tests._store_snapshot(sessions, replenishment_tests._bc(sales=[replenishment_tests._sale()]))
    [first] = replenishment_tests._evaluate(client)["results"]
    client.post(f"/api/approvals/{first['approval_id']}/decision",
                json={"decision": "rejected", "notes": "Too much: never more than 50 units."})

    assert policy_memory.analyze_queued(sessions) == 1

    lessons = _lessons(sessions)
    assert set(lessons) == {"rejection", "quantity_cap"}
    assert lessons["quantity_cap"].statement == (
        'Approver capped orders of SKU-1 at 50 PCS (1 time). Approver note: "never more than 50"'
    )
    [second] = replenishment_tests._evaluate(client)["results"]
    with sessions() as db:
        payload = db.get(Approval, second["approval_id"]).payload
    # The figures are unchanged; the approver sees what was learned before deciding.
    assert payload["reorder_quantity"] == first["quantity"]
    assert lessons["quantity_cap"].statement in [row["statement"] for row in payload["policy_lessons"]]

    client.post(f"/api/policy-lessons/{lessons['quantity_cap'].id}/status", json={"status": "retracted"})
    assert {row["status"] for row in client.get("/api/policy-lessons").json()["lessons"]} == {"active", "retracted"}
    with sessions() as db:
        assert [row["category"] for row in policy_memory.relevant_lessons(db, "SKU-1", [])] == ["rejection"]


def test_edits_before_release_are_learned_and_unchanged_releases_argue_against(api):
    _, sessions = api
    first = _dispatched(sessions)
    _watch(sessions, _order())  # Business Central set its own date on the new draft
    _watch(sessions, _order(quantity=50, expected="2027-01-15"))  # still a draft
    _watch(sessions, _order("Open", quantity=50, expected="2027-01-15"))

    assert policy_memory.analyze_queued(sessions) == 1

    lessons = _lessons(sessions)
    assert set(lessons) == {"quantity_cap", "delivery_delay"}
    # Against the draft Business Central created, not the date the app asked for.
    assert lessons["delivery_delay"].statement == "Vendor V1 delivery dates in Q1 were moved about 5 day(s) later (1 time)."
    with sessions() as db:
        observation = db.scalar(select(PolicyObservation).where(PolicyObservation.approval_id == first))
        assert (observation.outcome, observation.status) == ("edited", "learned")

    _dispatched(sessions)
    _watch(sessions, _order("Open", quantity=80))
    policy_memory.analyze_queued(sessions)

    assert _lessons(sessions)["quantity_cap"].contrary == 1
    assert "1 against" in _lessons(sessions)["quantity_cap"].statement


def test_a_cut_that_matches_the_supplier_confirmation_is_not_an_approver_cap(api):
    _, sessions = api
    approval_id = _dispatched(sessions)
    with sessions() as db:
        db.add(VendorConfirmationCheck(approval_id=approval_id, checked_by="a", result={"findings": [
            {"field": "quantity", "level": "differs", "confirmed": "40"},
        ]}))
        db.commit()
    _watch(sessions, _order("Open", quantity=40, vendor="V1"))

    policy_memory.analyze_queued(sessions)

    assert set(_lessons(sessions)) == {"vendor_short_supply"}


def test_a_new_unit_or_vendor_does_not_teach_a_quantity_cap_or_a_delay(api):
    _, sessions = api
    _dispatched(sessions)
    _watch(sessions, _order())
    _watch(sessions, _order("Open", quantity=2, unit="BOX", vendor="V2", expected="2027-01-20"))

    policy_memory.analyze_queued(sessions)

    assert set(_lessons(sessions)) == {"vendor_change"}


@pytest.mark.parametrize("seen_minutes_ago,outcome", [(5, "deleted"), (600, "unknown")])
def test_a_missing_draft_counts_as_deleted_only_if_it_was_seen_recently(api, seen_minutes_ago, outcome):
    _, sessions = api
    _dispatched(sessions)
    now = datetime.now(timezone.utc)
    _watch(sessions, _order(), now=now - timedelta(minutes=seen_minutes_ago))
    _watch(sessions, None, now=now)

    policy_memory.analyze_queued(sessions)

    with sessions() as db:
        assert db.scalar(select(PolicyObservation)).outcome == outcome
    assert set(_lessons(sessions)) == ({"rejection"} if outcome == "deleted" else set())


def test_a_deleted_order_is_told_apart_from_other_read_failures():
    config = BusinessCentralReadConfig(
        tenant_id=TENANT, environment="Sandbox", company_id=COMPANY, client_id=CLIENT, client_secret="x",
        enabled=True,
    )

    def handle(request):
        if "oauth2" in request.url.path:
            return httpx.Response(200, json={"access_token": "t"})
        return httpx.Response(404)

    with BusinessCentralReadClient(config, transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(BusinessCentralOrderNotFound):
            client.read_purchase_order("44444444-4444-4444-4444-444444444444")


def test_vendor_lessons_reach_the_sourcing_risk_rating_and_item_lessons_do_not():
    vendor = {"approved": True, "approved_skus": ["SKU-1"], "unit_cost": 5, "lead_time_days": 7}
    seen = {}

    def rate(notes):
        seen.update(notes)
        return {"V1": 0.3}

    result = allocate_sourcing({
        "sku": "SKU-1", "calculated_deficit": 10, "transfer_options": [],
        "vendor_options": [{**vendor, "vendor_id": "V1", "on_time_rate": 0.95},
                           {**vendor, "vendor_id": "V2", "on_time_rate": 0.9}],
        "policy_lessons": [
            {"category": "delivery_delay", "vendor_id": "V1", "statement": "V1 is late in Q4."},
            {"category": "quantity_cap", "vendor_id": None, "statement": "Cap 50."},
        ],
    }, risk_interpreter=rate)

    assert seen == {"V1": "Lessons from past approver decisions: V1 is late in Q4."}
    assert result["selected_vendor_id"] == "V2"
