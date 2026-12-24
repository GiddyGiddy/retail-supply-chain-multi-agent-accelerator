from datetime import date, datetime, timedelta, timezone

import pytest

import src.app as api_app
import test_replenishment as replenishment_tests
from agents.demand_inventory.demand_scenario import Proposal
from src.demand_inventory.demand_scenario import daily_increase, evidence_for, extra_units, validate
from src.models import ExternalContextReport, PurchaseOrderDispatch
from test_allocation_validation import _store_snapshot
from test_replenishment import _approvals, _bc, _day, _evaluate, _item

api = replenishment_tests.api
planning = replenishment_tests.planning

TODAY = datetime.now(timezone.utc).date()


@pytest.fixture(autouse=True)
def scenarios(monkeypatch):
    monkeypatch.setenv("DEMAND_SCENARIOS_ENABLED", "true")


def _report(sessions, *, items=("SKU-1",), quote="Stores expect a heatwave promotion next week."):
    with sessions() as db:
        report = ExternalContextReport(
            source="Retail bulletin", observed_at=datetime.now(timezone.utc),
            expires_at=datetime.now(timezone.utc) + timedelta(days=30), approved_by="planner",
            result={"summary": "A model summary that is not evidence.", "item_numbers": list(items),
                    "candidates": [{"fact": "f", "evidence_quote": quote, "verification": "unverified"}]},
        )
        db.add(report)
        db.commit()
        return report.id


def _model(monkeypatch, level="high", quote="heatwave promotion", days=13):
    asked = []

    def propose(facts):
        asked.append(facts)
        return [
            Proposal(evidence_id=item["id"], level=level, period_start=TODAY.isoformat(),
                     period_end=_day(days), quote=quote, rationale="More demand.")
            for item in facts["evidence"]
        ]

    monkeypatch.setattr("src.demand_inventory.demand_scenario.propose", propose)
    return asked


def _decide(client, approval_id, decision="approved", **extra):
    return client.post(f"/api/approvals/{approval_id}/decision", json={"decision": decision, **extra})


def test_only_quoted_evidence_is_kept_and_limited_to_what_it_supports():
    context = {"sources": [{"source": "openweathermap", "observations": [
        {"status": "available", "location_id": "DE", "forecast_for": f"{_day(2)}T12:00:00+00:00",
         "conditions": ["Snow"], "temperature_c": -12},
        {"status": "available", "location_id": "DE", "forecast_for": f"{_day(3)}T12:00:00+00:00",
         "conditions": ["Clouds"], "temperature_c": 5},
    ]}], "reports": []}
    [snow] = evidence_for(context, "SKU-1", TODAY)
    proposal = dict(evidence_id=snow.id, level="medium", period_start=_day(-3), period_end=_day(30), quote="snow")

    [kept] = validate([
        Proposal(**proposal),
        Proposal(**{**proposal, "quote": "heatwave"}),
        Proposal(**{**proposal, "evidence_id": "weather:elsewhere"}),
    ], [snow], TODAY)

    assert (kept["type"], kept["percent"], kept["from"], kept["to"]) == ("weather_surge", 10, _day(0), _day(2))


def test_overlapping_increases_do_not_add_up():
    rows = [
        {"level": "high", "from": "2026-03-01", "to": "2026-03-07"},
        {"level": "low", "from": "2026-03-01", "to": "2026-03-14"},
    ]

    assert daily_increase(rows, date(2026, 3, 1)) == 0.20
    assert daily_increase(rows, date(2026, 3, 10)) == 0.05
    assert extra_units(rows, 70, 14, date(2026, 3, 1)) == 18  # 7 days at 2.0 and 7 at 0.5


def test_the_increase_is_offered_beside_the_base_quantity_and_only_applied_when_ticked(api, planning, monkeypatch):
    client, sessions = api
    planning(_item("SKU-1", weekly_demand=70))
    report_id = _report(sessions)
    asked = _model(monkeypatch)
    _store_snapshot(sessions, _bc(stock="10"))

    [result] = _evaluate(client)["results"]

    # 50 safety stock + 140 over 14 days - 10; the increase adds 20% of the demand.
    assert result["quantity"] == 180
    [approval] = _approvals(sessions)
    scenario = approval.payload["scenario"]
    assert (scenario["extra_units"], scenario["quantities"]) == (28, {"standard": 208})
    assert scenario["adjustments"][0]["evidence_id"] == f"report:{report_id}"
    assert "model summary" not in asked[0]["evidence"][0]["text"]

    _store_snapshot(sessions, _bc(stock="10"), age=timedelta(minutes=4))
    assert _evaluate(client)["results"][0]["outcome"] == "already_open"
    assert len(asked) == 1

    assert _decide(client, approval.id, include_forecast_increase=True).status_code == 200
    with sessions() as db:
        payload = db.get(PurchaseOrderDispatch, approval.id).approved_payload
    assert (payload["reorder_quantity"], payload["po_draft"]["lines"][0]["quantity"]) == (208, 208)
    assert payload["scenario"]["included"] is True and payload["planning_snapshot_id"]


def test_approving_without_the_tick_keeps_the_base_quantity(api, planning, monkeypatch):
    client, sessions = api
    planning(_item("SKU-1", weekly_demand=70))
    _report(sessions)
    _model(monkeypatch)
    _store_snapshot(sessions, _bc(stock="10"))
    [result] = _evaluate(client)["results"]

    assert _decide(client, result["approval_id"]).status_code == 200

    with sessions() as db:
        assert db.get(PurchaseOrderDispatch, result["approval_id"]).approved_payload["reorder_quantity"] == 180


def test_a_proposal_only_for_the_scenario_needs_the_tick_and_can_be_rejected_freely(api, planning, monkeypatch):
    client, sessions = api
    planning(_item("SKU-1", weekly_demand=70))
    _report(sessions)
    _model(monkeypatch)
    # 190 covers 50 safety + 140 forecast exactly.
    _store_snapshot(sessions, _bc(stock="190"))

    [result] = _evaluate(client)["results"]

    assert (result["outcome"], result["quantity"]) == ("proposed", 28)
    assert _decide(client, result["approval_id"]).status_code == 422
    assert _decide(client, result["approval_id"], "rejected").status_code == 200

    # The rejection was of the scenario; a real shortage is still proposed.
    _store_snapshot(sessions, _bc(stock="10"), age=timedelta(minutes=4))
    assert _evaluate(client)["results"][0]["outcome"] == "proposed"


def test_reports_without_the_item_tag_are_not_evidence(api, planning, monkeypatch):
    client, sessions = api
    planning(_item("SKU-1", weekly_demand=70))
    _report(sessions, items=("SKU-2",))
    asked = _model(monkeypatch)
    _store_snapshot(sessions, _bc(stock="10"))

    _evaluate(client)

    assert asked == [] and "scenario" not in _approvals(sessions)[0].payload


def test_an_uploaded_report_keeps_its_item_tags(api, monkeypatch):
    client, _ = api
    monkeypatch.setattr(
        api_app, "summarize_approved_report",
        lambda text: type("Summary", (), {"model_dump": lambda self: {"summary": "s", "candidates": []}})(),
    )
    now = datetime.now(timezone.utc)

    response = client.post("/api/external-context/reports", json={
        "source": "Bulletin", "observed_at": now.isoformat(), "expires_at": (now + timedelta(days=3)).isoformat(),
        "text": "Port strike announced.", "approved_and_sanitized": True, "item_numbers": ["SKU-1"],
    })

    assert response.status_code == 201, response.text
    assert client.get("/api/external-context").json()["reports"][0]["item_numbers"] == ["SKU-1"]
