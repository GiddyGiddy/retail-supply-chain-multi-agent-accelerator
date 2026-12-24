from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

import src.app as api_app
import test_replenishment as replenishment_tests
from src.demand_inventory.forecast import baseline_forecast, item_forecast, smooth
from src.integrations.business_central_reader import (
    BusinessCentralReadClient, BusinessCentralReadError, DemandSnapshot,
)
from src.demand_inventory.projection import project
from test_allocation_validation import _store_snapshot
from test_business_central_reader import CLIENT, COMPANY, TENANT
from test_delay_impact import _bc as delayed_bc, _day, _prepare, _sale, _track
from test_replenishment import _approvals, _bc, _evaluate, _item

api = replenishment_tests.api
planning = replenishment_tests.planning

TODAY = date(2026, 3, 4)  # a Wednesday
MONDAY = date(2026, 3, 2)


@pytest.fixture(autouse=True)
def forecasting(monkeypatch):
    monkeypatch.setenv("DEMAND_FORECAST_ENABLED", "true")


def _history(quantities, *, sku="SKU-1", location="", today=None):
    """Weekly sales for the weeks before this one, oldest first."""
    today = today or datetime.now(timezone.utc).date()
    monday = today - timedelta(days=today.weekday())
    return [
        {"item_number": sku, "location_code": location, "quantity": str(quantity),
         "week_start": (monday - timedelta(weeks=len(quantities) - index)).isoformat()}
        for index, quantity in enumerate(quantities)
    ]


def _demand(rows):
    return DemandSnapshot(items=[], sales_lines=[], weekly_sales=rows, history_start=date(2025, 9, 1))


def test_a_bulk_week_does_not_raise_the_forecast():
    steady = smooth([10, 10, 10, 10, 10])
    spiked = smooth([10, 10, 10, 10, 500])

    assert (steady.weekly, steady.capped_weeks) == (10, 0)
    assert (spiked.weekly, spiked.capped_weeks) == (16, 1)  # 10 + 0.3 * (30 - 10), not 157
    assert smooth([10, 10, 10]) is None


def test_the_forecast_is_kept_by_item_location_and_week():
    rows = _history([4] * 6, location="EAST", today=TODAY) + _history([6] * 6, location="WEST", today=TODAY)
    # The current week is incomplete, so it is left out.
    rows.append({"item_number": "SKU-1", "location_code": "EAST", "week_start": MONDAY, "quantity": "99"})
    demand = _demand(rows)

    assert item_forecast(demand, "SKU-1", TODAY).weekly == 10
    assert baseline_forecast(demand, "SKU-1", TODAY, 2) == {
        ("SKU-1", "EAST", TODAY): 4, ("SKU-1", "EAST", TODAY + timedelta(weeks=1)): 4,
        ("SKU-1", "WEST", TODAY): 6, ("SKU-1", "WEST", TODAY + timedelta(weeks=1)): 6,
    }


@pytest.mark.parametrize("later_receipt, trajectory, recovers", [
    (100, "temporary_bridge_gap", 10), (5, "structural_deficit", None),
])
def test_a_shortfall_is_a_temporary_gap_only_if_later_supply_lifts_stock_again(later_receipt, trajectory, recovers):
    result = project(
        on_hand=Decimal(30), safety_stock=Decimal(20), receipts=[(TODAY + timedelta(days=10), Decimal(later_receipt))],
        orders=[(TODAY + timedelta(days=3), "SO-1", Decimal(25))], weekly_forecast=Decimal(7), today=TODAY,
        horizon_days=14,
    )

    # Open orders consume their week's forecast, so the first week's demand is 25, not 32.
    assert result["weeks"][0]["forecast"] == "0" and result["weeks"][0]["end"] == "5"
    assert result["trajectory"] == trajectory
    assert result["below_safety_from"] == (TODAY + timedelta(days=3)).isoformat()
    assert result["recovers_on"] == (None if recovers is None else (TODAY + timedelta(days=recovers)).isoformat())


def test_one_off_orders_are_added_to_the_forecast_instead_of_consuming_it():
    facts = dict(
        on_hand=Decimal(100), safety_stock=Decimal(0), receipts=[], weekly_forecast=Decimal(7), today=TODAY,
        orders=[(TODAY, "SO-9", Decimal(50))], horizon_days=7,
    )

    assert project(**facts)["weeks"][0]["end"] == "50"
    assert Decimal(project(**facts, one_off={"SO-9"})["weeks"][0]["end"]) == Decimal(43)


def test_an_item_without_a_planned_forecast_is_ordered_on_its_sales_history(api, planning):
    client, sessions = api
    planning(_item("SKU-1", safety_stock=0))
    snapshot = _bc(stock="0")
    snapshot["demand"].update(weekly_sales=_history([20] * 8), history_start="2025-01-06")
    _store_snapshot(sessions, snapshot)

    [result] = _evaluate(client)["results"]

    # 20 a week over the 14-day lead time.
    assert result["quantity"] == 40
    payload = _approvals(sessions)[0].payload
    assert payload["demand_forecast"]["weekly"] == 20 and payload["demand_forecast"]["weeks"] == 8
    assert "from 8 weeks of sales history" in payload["summary"]
    # Nothing is on the way, so stock stays below zero and a new order is needed.
    assert payload["projection"]["trajectory"] == "structural_deficit"


def test_a_planned_weekly_demand_wins_over_the_history(api, planning):
    client, sessions = api
    planning(_item("SKU-1", safety_stock=0, weekly_demand=7))
    snapshot = _bc(stock="0")
    snapshot["demand"].update(weekly_sales=_history([20] * 8), history_start="2025-01-06")
    _store_snapshot(sessions, snapshot)

    assert _evaluate(client)["results"][0]["quantity"] == 14


def test_a_vendor_that_arrives_before_stock_runs_out_beats_a_cheaper_late_one(api, planning):
    client, sessions = api
    planning(_item("SKU-1", safety_stock=0, weekly_demand=7, vendors=[
        {"vendor_id": "CHEAP", "unit_cost": 1.0, "lead_time_days": 40},
        {"vendor_id": "FAST", "unit_cost": 2.0, "lead_time_days": 1},
    ]))
    _store_snapshot(sessions, _bc(stock="10"))

    _evaluate(client)

    payload = _approvals(sessions)[0].payload
    assert payload["selected_vendor_id"] == "FAST"
    assert payload["sourcing_analysis"]["needed_by"] == payload["projection"]["stockout_from"]
    fast, cheap = payload["sourcing_analysis"]["ranking"]
    assert fast["days_late"] == 0 and cheap["source_id"] == "CHEAP" and cheap["days_late"] > 0


def test_delay_impact_projects_stock_with_the_late_dates(api):
    client, sessions = _prepare(api, delayed_bc([_sale("SO-HIT", "SKU-4401", 300, 12)]))
    _track(sessions, ocean=20)

    report = client.get("/api/delay-impacts").json()

    projection = next(item for item in report["items"] if item["item_number"] == "SKU-4401")["projection"]
    # 100 on hand and 100 on time; the other 500 only on day 23, so 100 are missing until then.
    assert (projection["stockout_from"], projection["recovers_on"], projection["bridge_quantity"]) == (
        _day(12), _day(23), "100",
    )
    assert projection["trajectory"] == "temporary_bridge_gap"


def test_sales_history_is_read_weekly_by_location_with_the_ledger_as_fallback(monkeypatch):
    calls = []

    def pages(self, path, token, **options):
        calls.append((path, options.get("where")))
        if path == "itemSalesHistory":
            if fail:
                raise BusinessCentralReadError("not published")
            return [
                {"itemNumber": "SKU-1", "locationCode": "EAST", "postingDate": "2026-02-24", "quantity": -8},
                {"itemNumber": "SKU-1", "locationCode": "EAST", "postingDate": "2026-02-26", "quantity": 2},
                {"itemNumber": "OTHER", "locationCode": "", "postingDate": "2026-02-26", "quantity": -5},
            ]
        return [{"itemNumber": "SKU-1", "entryType": "Sale", "postingDate": "2026-02-24", "quantity": -3}]

    monkeypatch.setattr(BusinessCentralReadClient, "_access_token", lambda self: "token")
    monkeypatch.setattr(BusinessCentralReadClient, "_pages", pages)
    config = api_app.BusinessCentralReadConfig(
        tenant_id=TENANT, client_id=CLIENT, client_secret="s", company_id=COMPANY, environment="Sandbox",
        enabled=True, planning_api=True, history_weeks=4,
    )
    fail = False
    with BusinessCentralReadClient(config) as client:
        rows, start, by_location = client._sales_history("token", {"SKU-1"}, TODAY)

    assert (start, by_location) == (date(2026, 2, 2), True)
    assert [(row.location_code, row.week_start, row.quantity) for row in rows] == [("EAST", date(2026, 2, 23), 6)]
    assert calls[-1] == ("itemSalesHistory", "postingDate ge 2026-02-02")

    fail = True
    with BusinessCentralReadClient(config) as client:
        rows, _, by_location = client._sales_history("token", {"SKU-1"}, TODAY)

    assert not by_location and [row.quantity for row in rows] == [3]
    assert calls[-1] == ("itemLedgerEntries", "entryType eq 'Sale' and postingDate ge 2026-02-02")
