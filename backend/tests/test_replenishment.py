from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

import src.app as api_app
import test_allocation_validation as allocation_tests
from src.integrations.business_central_reader import BusinessCentralReadClient
from src.models import Approval, ReplenishmentRun
from src.planning import PlanningError, load_planning
from src.replenishment import run_scheduled
from test_allocation_validation import _store_snapshot
from test_business_central_reader import CLIENT, COMPANY, TENANT, _line, _order

api = allocation_tests.api
TODAY = datetime.now(timezone.utc).date()


def _day(offset: int) -> str:
    return (TODAY + timedelta(days=offset)).isoformat()


@pytest.fixture
def planning(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("REPLENISHMENT_REJECTION_COOLDOWN_DAYS", raising=False)
    path = tmp_path / "planning.json"

    def write(*items) -> None:
        import json

        path.write_text(json.dumps({"items": list(items)}), encoding="utf-8")

    monkeypatch.setenv("REPLENISHMENT_PLANNING_FILE", str(path))
    write(_item("SKU-1"))
    return write


def _item(sku, **overrides):
    return {
        "sku": sku, "safety_stock": 50, "currency": "EUR",
        "vendors": [{"vendor_id": "V1", "unit_cost": 2.0, "lead_time_days": 14}], **overrides,
    }


def _po_line(sku="SKU-1", quantity=30, due=7, unit="PCS"):
    return {
        "id": "55555555-5555-5555-5555-555555555555", "sequence": 10000, "item_number": sku, "item_id": None,
        "item_variant_id": None, "location_id": None, "unit_of_measure": unit, "quantity": str(quantity),
        "received_quantity": "0", "expected_receipt_date": None if due is None else _day(due), "etag": None,
    }


def _sale(sku="SKU-1", quantity=20, due=3):
    return {
        "order_number": "SO-1", "sequence": 10000, "item_number": sku, "item_variant_id": None,
        "location_id": None, "unit_of_measure": "PCS", "quantity": str(quantity), "shipped_quantity": "0",
        "shipment_date": _day(due),
    }


def _bc(*, stock="10.5", open_lines=(), drafts=(), sales=(), requested=("SKU-1",), blocked=False):
    orders = [{"id": "00000000-0000-4000-8000-000000000001", "number": "PO-1", "status": "Open",
               "last_modified": None, "lines": list(open_lines)}] if open_lines else []
    return {
        "company_id": allocation_tests.COMPANY, "fetched_at": datetime.now(timezone.utc).isoformat(), "orders": orders,
        "demand": {
            "items": [{"number": sku, "inventory": stock, "base_unit": "PCS", "blocked": blocked} for sku in requested],
            "sales_lines": list(sales), "requested_items": list(requested), "unreleased_receipts": list(drafts),
        },
    }


def _evaluate(client):
    response = client.post("/api/replenishment/evaluate")
    assert response.status_code == 200
    return response.json()


def _approvals(sessions):
    with sessions() as db:
        return db.scalars(select(Approval)).all()


def test_proposes_the_shortfall_from_live_stock_sales_and_open_and_draft_orders(api, planning):
    client, sessions = api
    _store_snapshot(sessions, _bc(open_lines=[_po_line(quantity=15)], drafts=[_po_line(quantity=5)], sales=[_sale()]))

    [result] = _evaluate(client)["results"]

    # Reorder point 50 + 20 sold, less 10 on hand (rounded down), 15 released and 5 in draft.
    assert (result["outcome"], result["quantity"]) == ("proposed", 40)
    [approval] = _approvals(sessions)
    line = approval.payload["po_draft"]["lines"][0]
    assert (line["quantity"], line["unit_price"], line["unit_of_measure"]) == (40, 2.0, "PCS")
    assert approval.payload["selected_vendor_id"] == "V1"
    assert approval.status == "pending"

    [repeat] = _evaluate(client)["results"]
    assert (repeat["outcome"], repeat["approval_id"]) == ("already_open", approval.id)
    assert len(_approvals(sessions)) == 1


def test_rejection_is_respected_for_the_cooldown(api, planning, monkeypatch):
    client, sessions = api
    _store_snapshot(sessions, _bc())
    [first] = _evaluate(client)["results"]
    client.post(f"/api/approvals/{first['approval_id']}/decision", json={"decision": "rejected"})

    assert _evaluate(client)["results"][0]["outcome"] == "recently_rejected"
    monkeypatch.setenv("REPLENISHMENT_REJECTION_COOLDOWN_DAYS", "0")
    assert _evaluate(client)["results"][0]["outcome"] == "proposed"


@pytest.mark.parametrize("snapshot,outcome,message", [
    (_bc(stock="500"), "no_order", "No order is needed"),
    (_bc(requested=("OTHER",)), "skipped", "Not in the snapshot"),
    (_bc(blocked=True), "skipped", "blocked"),
    (_bc(open_lines=[_po_line(unit="BOX")]), "skipped", "unit other than the base unit"),
    (_bc(drafts=[_po_line(due=None)]), "skipped", "no expected receipt date"),
])
def test_ambiguous_or_covered_items_are_never_ordered(api, planning, snapshot, outcome, message):
    client, sessions = api
    _store_snapshot(sessions, snapshot)

    [result] = _evaluate(client)["results"]

    assert result["outcome"] == outcome and message in result["message"]
    assert _approvals(sessions) == []


def test_stale_snapshot_and_invalid_planning_file_stop_evaluation(api, planning):
    client, sessions = api
    _store_snapshot(sessions, _bc(), age=timedelta(hours=30))
    assert _evaluate(client)["status"] == "unavailable"

    planning(_item("SKU-1", safty_stock=1))
    response = client.post("/api/replenishment/evaluate")
    assert response.status_code == 503 and "safty_stock" in response.json()["detail"]
    planning(_item("SKU-1"), _item("SKU-1"))
    with pytest.raises(PlanningError, match="only once"):
        load_planning()


def test_scheduled_run_syncs_planned_items_once_per_slot(api, planning, monkeypatch):
    client, sessions = api
    for name, value in {
        "BC_READ_ENABLED": "true", "BC_READ_CLIENT_ID": CLIENT, "BC_READ_CLIENT_SECRET": "x",
        "BC_TENANT_ID": TENANT, "BC_COMPANY_ID": COMPANY, "BC_ENVIRONMENT": "Sandbox",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("BC_CLIENT_ID", raising=False)
    calls = []

    def handle(request):
        path = request.url.path
        if "oauth2" in path:
            return httpx.Response(200, json={"access_token": "t"})
        assert request.method == "GET"
        calls.append(path)
        if path.endswith("/purchaseOrders"):
            return httpx.Response(200, json={"value": [_order(status="Draft")]})
        if path.endswith("/purchaseOrderLines"):
            return httpx.Response(200, json={"value": [
                _line(quantity=5, receivedQuantity=0, expectedReceiptDate=_day(5)),
            ]})
        if path.endswith("/items"):
            return httpx.Response(200, json={"value": [
                {"number": "SKU-1", "inventory": 10, "baseUnitOfMeasureCode": "PCS", "blocked": False},
            ]})
        assert path.endswith("/salesOrders")
        return httpx.Response(200, json={"value": []})

    monkeypatch.setattr(api_app, "verify_sandbox_target", lambda *args: None)
    monkeypatch.setattr(api_app, "BusinessCentralReadClient", lambda config: BusinessCentralReadClient(
        config, transport=httpx.MockTransport(handle)
    ))
    now = datetime.now(timezone.utc)

    run_scheduled(sessions, api_app._sync_and_evaluate, now=now)
    first_calls = len(calls)
    run_scheduled(sessions, api_app._sync_and_evaluate, now=now)

    assert len(calls) == first_calls
    status = client.get("/api/replenishment/status").json()
    assert status["last_run"]["status"] == "complete"
    # No open PO mentions the item, yet it is read and its draft order is counted.
    assert status["last_run"]["report"]["results"][0]["quantity"] == 35
    with sessions() as db:
        assert len(db.scalars(select(ReplenishmentRun)).all()) == 1


def test_scheduled_failure_is_recorded(api, planning):
    _, sessions = api

    def fail(db):
        raise PlanningError("broken file")

    run_scheduled(sessions, fail)
    with sessions() as db:
        [run] = db.scalars(select(ReplenishmentRun)).all()
        assert (run.status, run.report["reason"]) == ("failed", "broken file")
