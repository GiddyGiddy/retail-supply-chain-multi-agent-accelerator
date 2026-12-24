from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

import src.app as api_app
import test_allocation_validation as allocation_tests
from src.integrations.business_central_reader import BusinessCentralReadClient, BusinessCentralReadError
from src.models import (
    Approval, BusinessCentralOrderSnapshot, PurchaseOrderDispatch, PurchaseOrderDispatchAttempt, ReplenishmentRun,
)
from src.planning import PlanningError, from_business_central, load_planning
from src.demand_inventory.replenishment import run_scheduled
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


def test_a_larger_shortage_replaces_the_pending_proposal(api, planning):
    client, sessions = api
    _store_snapshot(sessions, _bc(stock="10"))
    [first] = _evaluate(client)["results"]

    _store_snapshot(sessions, _bc(stock="10", sales=[_sale(quantity=500)]), age=timedelta(minutes=4))
    [second] = _evaluate(client)["results"]

    assert (first["quantity"], second["outcome"], second["quantity"]) == (40, "proposed", 540)
    assert "Replaces the pending proposal for 40 units" in second["message"]
    statuses = {approval.id: approval.status for approval in _approvals(sessions)}
    assert statuses == {first["approval_id"]: "superseded", second["approval_id"]: "pending"}
    old = client.post(f"/api/approvals/{first['approval_id']}/decision", json={"decision": "approved"})
    assert old.status_code == 409

    # A smaller need keeps the pending proposal.
    _store_snapshot(sessions, _bc(stock="10"), age=timedelta(minutes=3))
    assert _evaluate(client)["results"][0]["outcome"] == "already_open"


def test_a_sent_draft_that_no_longer_covers_demand_is_flagged(api, planning):
    client, sessions = api
    _store_snapshot(sessions, _bc(stock="10"))
    [first] = _evaluate(client)["results"]
    client.post(f"/api/approvals/{first['approval_id']}/decision", json={"decision": "approved"})

    [held] = _evaluate(client)["results"]
    assert (held["outcome"], held["attention"]) == ("already_open", False)

    _store_snapshot(sessions, _bc(stock="10", sales=[_sale(quantity=100)]), age=timedelta(minutes=4))
    [grown] = _evaluate(client)["results"]
    assert (grown["outcome"], grown["attention"]) == ("already_open", True)
    assert "is too small: 140 are needed" in grown["message"]

    with sessions() as db:
        dispatch = db.get(PurchaseOrderDispatch, first["approval_id"])
        dispatch.status = "created"
        db.add(PurchaseOrderDispatchAttempt(approval_id=dispatch.approval_id, started_by="approver"))
        db.commit()
    # Read after the draft PO was created.
    _store_snapshot(
        sessions, _bc(stock="10", drafts=[_po_line(quantity=40)], sales=[_sale(quantity=100)]),
        age=timedelta(seconds=-1),
    )

    [result] = _evaluate(client)["results"]

    assert (result["outcome"], result["quantity"], result["attention"]) == ("already_open", 100, True)
    assert "100 more are needed" in result["message"]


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


def _card(number="SKU-1", **overrides):
    return {
        "number": number, "vendor_number": "V1", "reorder_point": "0", "safety_stock": "50",
        "minimum_order_quantity": "0", "order_multiple": "0", "last_direct_cost": "2", "lead_time_days": 14,
        "vendor_currency": "", "local_currency": "EUR", "purchased": True, "ordering_blocked": False, **overrides,
    }


def _with_cards(cards, **snapshot):
    saved = _bc(**snapshot)
    saved["demand"]["planning_rows"] = cards
    return saved


@pytest.fixture
def cards_only(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("REPLENISHMENT_PLANNING_FILE", raising=False)
    monkeypatch.setenv("BC_PLANNING_API_ENABLED", "true")


def test_item_cards_plan_without_a_file_including_reorder_point_and_order_multiple(api, cards_only):
    client, sessions = api
    _store_snapshot(sessions, _with_cards([_card(reorder_point="80", order_multiple="25")], stock="10"))

    [result] = _evaluate(client)["results"]

    # The card's reorder point of 80 exceeds safety stock, and 70 short rounds up to a multiple of 25.
    assert (result["outcome"], result["quantity"], result["source"]) == ("proposed", 75, "business_central")


@pytest.mark.parametrize("change,message", [
    ({"purchased": False}, "production, assembly or transfer"),
    ({"ordering_blocked": True}, "blocked for purchasing"),
    ({"lead_time_days": -1}, "No lead time"),
    ({"last_direct_cost": "0"}, "no last direct cost"),
    ({"vendor_currency": "USD"}, "foreign currency"),
    ({"local_currency": "GBP"}, "Only USD and EUR"),
    ({"lead_time_days": 900}, "outside the supported range"),
])
def test_incomplete_item_cards_are_skipped(api, cards_only, change, message):
    client, sessions = api
    _store_snapshot(sessions, _with_cards([_card(**change)]))

    [result] = _evaluate(client)["results"]

    assert result["outcome"] == "skipped" and message in result["message"]
    assert _approvals(sessions) == []


def test_planning_file_overrides_the_item_card(api, planning, monkeypatch):
    client, sessions = api
    monkeypatch.setenv("BC_PLANNING_API_ENABLED", "true")
    planning(_item("SKU-1", safety_stock=20))
    card = _card(safety_stock="500", vendor_currency="USD")
    _store_snapshot(sessions, _with_cards([card], stock="0"))

    [result] = _evaluate(client)["results"]

    assert (result["quantity"], result["source"]) == (20, "planning_file")


def test_without_a_file_or_the_planning_page_nothing_is_evaluated(api, cards_only, monkeypatch):
    client, sessions = api
    _store_snapshot(sessions, _bc())
    assert "no Business Central planning data" in _evaluate(client)["reason"]
    monkeypatch.setenv("BC_PLANNING_API_ENABLED", "false")
    assert client.post("/api/replenishment/evaluate").status_code == 503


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


def _card_row(**overrides):
    """One row of the extension's item planning page."""
    return {
        "number": "SKU-1", "vendor_number": "CARD", "reorder_point": "0", "safety_stock": "50",
        "minimum_order_quantity": "0", "order_multiple": "0", "last_direct_cost": "4", "lead_time_days": 14,
        "vendor_currency": "", "local_currency": "EUR", "purchased": True, "ordering_blocked": False, **overrides,
    }


def test_catalog_vendors_with_a_current_price_become_alternatives_without_changing_the_quantity(api, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("REPLENISHMENT_PLANNING_FILE", raising=False)
    monkeypatch.setenv("BC_PLANNING_API_ENABLED", "true")
    client, sessions = api

    def vendor(number, lead=5, blocked=False):
        return {"item_number": "SKU-1", "vendor_number": number, "lead_time_days": lead, "blocked": blocked}

    def price(number, cost, **overrides):
        return {
            "item_number": "SKU-1", "vendor_number": number, "minimum_quantity": "0", "unit_cost": cost,
            "starting_date": "0001-01-01", "ending_date": "0001-01-01", **overrides,
        }

    # Due after the card vendor's 14 days, but within the slow alternative's 60.
    snapshot = _bc(stock="10", open_lines=[_po_line(quantity=25, due=30)])
    snapshot["demand"].update(
        planning_rows=[_card_row()],
        item_vendors=[vendor("SLOW", lead=60), vendor("BLOCKED", blocked=True), vendor("EXPIRED"),
                      vendor("DOLLAR"), vendor("NO-PRICE")],
        purchase_prices=[
            price("CARD", "3"), price("SLOW", "1"), price("BLOCKED", "1"),
            price("EXPIRED", "1", ending_date=_day(-1)), price("DOLLAR", "1", currency_code="USD"),
        ],
    )
    _store_snapshot(sessions, snapshot)

    assert _evaluate(client)["results"][0]["quantity"] == 40

    payload = _approvals(sessions)[0].payload
    ranking = payload["sourcing_analysis"]["ranking"]
    # The card vendor is priced at its current purchase price, not the last direct cost.
    assert {(c["source_id"], c["unit_cost"]) for c in ranking} == {("CARD", 3.0), ("SLOW", 1.0)}
    assert payload["selected_vendor_id"] == "SLOW"


def test_the_vendor_catalog_is_read_for_planned_items_and_is_optional(monkeypatch):
    published = True

    def pages(self, path, token, **options):
        if path == "itemPlanningParameters":
            return [{
                "number": "SKU-1", "vendorNumber": "CARD", "reorderPoint": 0, "safetyStockQuantity": 5,
                "minimumOrderQuantity": 0, "orderMultiple": 0, "lastDirectCost": 4, "leadTimeDays": 14,
                "vendorCurrencyCode": "", "localCurrencyCode": "EUR", "purchased": True, "orderingBlocked": False,
            }]
        if path in ("itemVendors", "purchasePrices") and not published:
            raise BusinessCentralReadError("not published")
        if path == "itemVendors":
            return [{"itemNumber": item, "vendorNumber": "V2", "leadTimeDays": 5, "blocked": False}
                    for item in ("SKU-1", "OTHER")]
        if path == "purchasePrices":
            return [{
                "itemNumber": "SKU-1", "vendorNumber": "V2", "minimumQuantity": 100, "directUnitCost": 2.5,
                "startingDate": "0001-01-01", "endingDate": "0001-01-01",
            }]
        return []

    monkeypatch.setattr(BusinessCentralReadClient, "_access_token", lambda self: "token")
    monkeypatch.setattr(BusinessCentralReadClient, "_pages", pages)
    config = api_app.BusinessCentralReadConfig(
        tenant_id=TENANT, client_id=CLIENT, client_secret="s", company_id=COMPANY, environment="Sandbox",
        enabled=True, planning_api=True,
    )

    with BusinessCentralReadClient(config) as client:
        demand = client.read_demand(set())

    assert [entry.item_number for entry in demand.item_vendors] == ["SKU-1"]
    [item], _ = from_business_central(demand.planning_rows, demand)
    # Its price starts at 100 units, so that is the least this vendor is ordered for.
    assert [(v.vendor_id, v.unit_cost, v.min_order_quantity) for v in item.vendors] == [
        ("CARD", 4.0, 1), ("V2", 2.5, 100),
    ]

    published = False
    with BusinessCentralReadClient(config) as client:
        demand = client.read_demand(set())

    assert demand.vendor_offers_error and demand.planning_rows and not demand.item_vendors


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
    with sessions() as db:
        db.add(BusinessCentralOrderSnapshot(
            id="expired", tenant_id=TENANT, environment="Sandbox", company_id=COMPANY,
            fetched_at=now - timedelta(days=30), snapshot={},
        ))
        db.commit()

    run_scheduled(sessions, api_app._sync_and_evaluate, now=now)
    first_calls = len(calls)
    run_scheduled(sessions, api_app._sync_and_evaluate, now=now)

    with sessions() as db:
        # Saving the new snapshot removed the unused old one.
        assert db.get(BusinessCentralOrderSnapshot, "expired") is None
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
