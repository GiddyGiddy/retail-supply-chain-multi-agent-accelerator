import json
from datetime import datetime, timedelta, timezone

import pytest

import src.app as api_app
import test_replenishment as replenishment_tests
from agents.demand_inventory import demand_triage as triage_agent
from src.integrations.business_central_reader import BusinessCentralReadClient, BusinessCentralReadError
from src.models import PurchaseOrderDispatch
from test_allocation_validation import _store_snapshot
from test_business_central_reader import CLIENT, COMPANY, TENANT
from test_replenishment import _approvals, _bc, _day, _evaluate, _item

api = replenishment_tests.api
planning = replenishment_tests.planning


@pytest.fixture(autouse=True)
def triage(monkeypatch):
    monkeypatch.setenv("DEMAND_TRIAGE_ENABLED", "true")
    monkeypatch.delenv("AZURE_OPENAI_ENDPOINT", raising=False)


def _order(number, quantity, *, customer="C1", due=3, ordered=-1, reference=""):
    return {
        "order_number": number, "sequence": 10000, "item_number": "SKU-1", "item_variant_id": None,
        "location_id": None, "unit_of_measure": "PCS", "quantity": str(quantity), "shipped_quantity": "0",
        "shipment_date": _day(due), "customer_number": customer, "order_date": _day(ordered),
        "external_document_number": reference,
    }


def _model(monkeypatch, categories):
    """A model that answers by order number; returns the facts it was given."""
    asked = []

    def classify(facts):
        asked.append(facts)
        return {
            candidate["id"]: (categories[candidate["order_number"]], "Because of the facts.")
            for candidate in facts["candidates"]
        }

    monkeypatch.setattr("src.demand_inventory.demand_triage.classify", classify)
    return asked


def _decide(client, approval_id, decision="approved", **extra):
    return client.post(f"/api/approvals/{approval_id}/decision", json={"decision": decision, **extra})


def test_a_duplicate_order_is_kept_in_the_proposal_until_a_person_chooses(api, planning):
    client, sessions = api
    _store_snapshot(sessions, _bc(stock="10", sales=[_order("SO-1", 30), _order("SO-2", 30, ordered=0)]))

    [result] = _evaluate(client)["results"]

    # Both orders count until a person decides: reorder point 50 + 60, less 10 on hand.
    assert result["quantity"] == 100
    [approval] = _approvals(sessions)
    check = approval.payload["demand_check"]
    assert (check["standard_quantity"], check["adjusted_quantity"], check["choice_required"]) == (100, 70, True)
    [flag] = check["flags"]
    assert (flag["order_number"], flag["same_as"], flag["category"], flag["source"]) == (
        "SO-2", "SO-1", "anomaly_or_duplicate", "rules",
    )

    assert _decide(client, approval.id).status_code == 422
    approved = _decide(client, approval.id, quantity_choice="adjusted")

    assert approved.status_code == 200
    with sessions() as db:
        payload = db.get(PurchaseOrderDispatch, approval.id).approved_payload
        assert (payload["reorder_quantity"], payload["po_draft"]["lines"][0]["quantity"]) == (70, 70)
        assert payload["total_estimated_cost"] == 140.0
        assert payload["demand_check"]["chosen"] == "adjusted"
        assert payload["planning_snapshot_id"] == approval.payload["planning_snapshot_id"]


def test_a_one_off_order_is_covered_on_top_of_the_forecast(api, planning, monkeypatch):
    client, sessions = api
    planning(_item("SKU-1", weekly_demand=14))
    asked = _model(monkeypatch, {"SO-9": "one_off_bulk_order"})
    orders = [_order("SO-1", 10, customer="C2"), _order("SO-9", 100)]
    _store_snapshot(sessions, _bc(stock="10", sales=orders))

    [result] = _evaluate(client)["results"]

    # Standard: 50 + max(28 forecast, 110 ordered) - 10. One-off: 50 + 100 + max(28, 10) - 10.
    assert result["quantity"] == 150
    check = _approvals(sessions)[0].payload["demand_check"]
    assert check["adjusted_quantity"] == 168
    assert check["adjusted"]["po_draft"]["lines"][0]["quantity"] == 168
    assert [row["order_number"] for row in asked[0]["candidates"]] == ["SO-9"]
    assert asked[0]["open_orders"][0]["customer_number"] == "C1"

    _store_snapshot(sessions, _bc(stock="10", sales=orders), age=timedelta(minutes=4))
    assert _evaluate(client)["results"][0]["outcome"] == "already_open"
    assert len(asked) == 1


def test_a_one_off_order_can_need_stock_when_the_standard_figure_does_not(api, planning, monkeypatch):
    client, sessions = api
    planning(_item("SKU-1", weekly_demand=14))
    _model(monkeypatch, {"SO-9": "one_off_bulk_order"})
    _store_snapshot(sessions, _bc(stock="160", sales=[_order("SO-9", 100)]))

    [result] = _evaluate(client)["results"]

    assert (result["outcome"], result["quantity"]) == ("proposed", 18)
    approval = _approvals(sessions)[0]
    assert approval.payload["demand_check"]["only_adjusted"] is True
    assert _decide(client, approval.id, quantity_choice="standard").status_code == 422
    assert _decide(client, approval.id, quantity_choice="adjusted").status_code == 200


def test_a_surge_keeps_the_standard_figures_and_needs_no_choice(api, planning, monkeypatch):
    client, sessions = api
    planning(_item("SKU-1", weekly_demand=14))
    _model(monkeypatch, {"SO-9": "sustained_market_surge"})
    _store_snapshot(sessions, _bc(stock="10", sales=[_order("SO-9", 100)]))

    [result] = _evaluate(client)["results"]

    approval = _approvals(sessions)[0]
    assert (result["quantity"], approval.payload["demand_check"]["choice_required"]) == (140, False)
    assert _decide(client, approval.id).status_code == 200


def test_a_choice_about_orders_that_changed_is_replaced_not_approved(api, planning):
    client, sessions = api
    _store_snapshot(sessions, _bc(stock="10", sales=[_order("SO-1", 30), _order("SO-2", 30, ordered=0)]))
    [first] = _evaluate(client)["results"]

    # The duplicate is deleted in Business Central, so less is needed than was proposed.
    _store_snapshot(sessions, _bc(stock="10", sales=[_order("SO-1", 30)]), age=timedelta(minutes=4))
    [second] = _evaluate(client)["results"]

    assert (second["outcome"], second["quantity"]) == ("proposed", 70)
    assert "because the orders or evidence behind it changed" in second["message"]
    assert _decide(client, first["approval_id"], quantity_choice="standard").status_code == 409


def test_rejecting_flagged_orders_does_not_block_the_corrected_proposal(api, planning):
    client, sessions = api
    _store_snapshot(sessions, _bc(stock="10", sales=[_order("SO-1", 30), _order("SO-2", 30, ordered=0)]))
    [first] = _evaluate(client)["results"]
    assert _decide(client, first["approval_id"], "rejected").status_code == 200

    _store_snapshot(
        sessions, _bc(stock="10", sales=[_order("SO-1", 30), _order("SO-2", 30, ordered=0)]),
        age=timedelta(minutes=4),
    )
    assert _evaluate(client)["results"][0]["outcome"] == "recently_rejected"

    _store_snapshot(sessions, _bc(stock="10", sales=[_order("SO-1", 30)]), age=timedelta(minutes=3))
    assert _evaluate(client)["results"][0]["outcome"] == "proposed"


def test_a_slow_sellers_normal_orders_are_not_called_unusual(api, planning, monkeypatch):
    client, sessions = api
    planning(_item("SKU-1", safety_stock=0))
    monkeypatch.setenv("DEMAND_FORECAST_ENABLED", "true")
    asked = _model(monkeypatch, {"SO-2": "one_off_bulk_order"})
    today = datetime.now(timezone.utc).date()
    monday = today - timedelta(days=today.weekday())
    # Sells about 6 units every third week, so the forecast is 2 a week.
    weekly = [{"item_number": "SKU-1", "location_code": "", "quantity": "6",
               "week_start": (monday - timedelta(weeks=n)).isoformat()} for n in (10, 7, 4, 1)]
    snapshot = _bc(stock="0", sales=[_order("SO-1", 12), _order("SO-2", 40)])
    snapshot["demand"].update(weekly_sales=weekly, history_start=(monday - timedelta(weeks=26)).isoformat())
    _store_snapshot(sessions, snapshot)

    _evaluate(client)

    # Twice the weekly forecast would flag both; only the order above three usual weeks is flagged.
    assert [row["order_number"] for row in asked[0]["candidates"]] == ["SO-2"]
    assert asked[0]["usual_selling_week"] == 6


def test_model_answers_outside_the_candidates_or_categories_are_ignored(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(triage_agent, "complete", lambda *_: json.dumps({"candidates": [
        {"id": "large:SO-1", "category": "cancel_the_order"},
        {"id": "large:SO-404", "category": "one_off_bulk_order"},
        {"id": "large:SO-2", "category": "one_off_bulk_order", "reason": "Annual order."},
    ]}))

    answers = triage_agent.classify({"candidates": [{"id": "large:SO-1"}, {"id": "large:SO-2"}]})

    assert answers == {"large:SO-2": ("one_off_bulk_order", "Annual order.")}


def test_sales_orders_are_read_with_customer_numbers_but_not_names(monkeypatch):
    line = {
        "documentId": "00000000-0000-4000-8000-000000000009", "sequence": 10000, "lineType": "Item",
        "lineObjectNumber": "SKU-1", "quantity": 5, "shippedQuantity": 0, "shipmentDate": _day(3),
        "unitOfMeasureCode": "PCS",
    }
    header = {
        "id": line["documentId"], "number": "SO-1", "customerNumber": "C1", "orderDate": _day(-1),
        "requestedDeliveryDate": _day(4), "externalDocumentNumber": "REF-7", "partialShipping": True,
        "salesOrderLines": [line],
    }
    requested = {}
    detail_rows = {
        "customerPriorities": [{"customerNumber": "C1", "priority": 1}, {"customerNumber": "C9", "priority": 2}],
        "salesOrderComments": [
            {"orderNumber": "SO-1", "lineNumber": 20000, "comment": "Launch on the 5th."},
            {"orderNumber": "SO-1", "lineNumber": 10000, "comment": "Key account."},
            {"orderNumber": "SO-9", "lineNumber": 10000, "comment": "Another order."},
        ],
    }

    def pages(self, path, token, **options):
        if path == "salesOrders":
            requested.update(options)
            return [header]
        if path == "items":
            return [{"number": "SKU-1", "inventory": 1, "baseUnitOfMeasureCode": "PCS", "blocked": False}]
        if path in detail_rows:
            if detail_rows[path] is None:
                raise BusinessCentralReadError("Extension 1.4 is not published")
            return detail_rows[path]
        return []

    monkeypatch.setattr(BusinessCentralReadClient, "_access_token", lambda self: "token")
    monkeypatch.setattr(BusinessCentralReadClient, "_pages", pages)
    config = api_app.BusinessCentralReadConfig(
        tenant_id=TENANT, client_id=CLIENT, client_secret="s", company_id=COMPANY, environment="Sandbox",
        enabled=True, planning_api=True, order_details=True,
    )
    with BusinessCentralReadClient(config) as client:
        demand = client.read_demand({"SKU-1"})

    [sale] = demand.sales_lines
    assert (sale.customer_number, sale.external_document_number, sale.partial_shipping) == ("C1", "REF-7", True)
    assert "customerName" not in requested["fields"]
    assert demand.customer_priorities == {"C1": 1}
    assert demand.order_comments == {"SO-1": ["Key account.", "Launch on the 5th."]}

    detail_rows["customerPriorities"] = None
    with BusinessCentralReadClient(config) as client:
        demand = client.read_demand({"SKU-1"})

    assert demand.order_details_error == "Extension 1.4 is not published"
    assert len(demand.sales_lines) == 1
