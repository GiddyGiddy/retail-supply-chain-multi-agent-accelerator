import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

import agents.orchestrator.trade_off as trade_off
import agents.procurement_vendor.vendor_confirmation as extraction_module
import src.orchestrator.exception_options as exception_options
import test_allocation_validation as allocation_tests
import test_vendor_confirmation as vendor_tests
from src.orchestrator.exception_strategy import analyze_queued, detect_demand_spikes
from src.external_context.collection import get_latest
from src.integrations.business_central_reader import OpenPurchaseOrders
from src.data_quality.manifests import manifest_scope_from_env
from src.models import Approval, BusinessCentralOrderSnapshot, ExceptionCase, ExternalContextLiveRun
from src.planning import load_planning
from src.procurement_vendor.purchase_order_dispatch import _validated_draft
from test_allocation_validation import _store_snapshot
from test_delay_impact import _bc, _day, _po, _prepare, _sale, _track
from test_vendor_confirmation import EMAIL, _model_answer

api = allocation_tests.api
draft_order = vendor_tests.draft_order


def _check(client, approval_id, text=EMAIL):
    return client.post(f"/api/approvals/{approval_id}/vendor-confirmation", json={"text": text})


def _vendor(vendor_id, cost, lead, delivery=0, on_time=0.9):
    return {"vendor_id": vendor_id, "unit_cost": cost, "lead_time_days": lead,
            "delivery_cost": delivery, "on_time_rate": on_time}


@pytest.fixture(autouse=True)
def strategy(tmp_path, monkeypatch):
    path = tmp_path / "planning.json"
    path.write_text(json.dumps({"items": [{
        "sku": sku, "safety_stock": 20, "currency": "EUR",
        # The first is too slow to help, the second is cheapest in time and the third most reliable.
        "vendors": [_vendor("SLOW", 4, 30), _vendor("FAST", 6, 5, 50, 0.8), _vendor("BEST", 7, 3, 0, 0.99)],
    } for sku in ("SKU-4401", "1928-S")]}))
    monkeypatch.setenv("REPLENISHMENT_PLANNING_FILE", str(path))
    monkeypatch.setenv("EXCEPTION_STRATEGY_ENABLED", "true")
    monkeypatch.setattr(trade_off, "llm_configured", lambda: False)


def _model(monkeypatch, answer):
    seen = []

    def create(**kwargs):
        seen.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(answer)))])

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    client.with_options = lambda **_: client
    monkeypatch.setattr(trade_off, "llm_configured", lambda: True)
    monkeypatch.setattr(trade_off, "llm_client", lambda: client)
    return seen


def _ranking(*order, **extra):
    return {"summary": "Summary", "ranking": [{"option": key, "rationale": f"why {key}"} for key in order], **extra}


def _delayed(api):
    client, sessions = _prepare(api, _bc([_sale("SO-HIT", "SKU-4401", 300, 12)]))
    _track(sessions, ocean=20)
    assert client.get("/api/delay-impacts").status_code == 200
    return client, sessions


def _cases(client):
    response = client.get("/api/exceptions")
    assert response.status_code == 200, response.text
    return response.json()


def _options(case):
    return {option["key"]: option for option in case["options"]}


def test_a_delay_is_costed_ranked_and_option_a_becomes_a_proposal(api):
    client, sessions = _delayed(api)
    [queued] = _cases(client)
    assert (queued["kind"], queued["status"]) == ("delay", "queued")

    assert analyze_queued(sessions) == 1
    assert client.get("/api/delay-impacts").status_code == 200  # the same delay is not queued again

    [case] = _cases(client)
    options = _options(case)
    # 100 of the 600 ordered arrive on time, so 100 of the 300 sold wait until the late shipment.
    a = options["A"]
    assert (a["vendor_id"], a["quantity"], a["total"], a["units_short_after"], a["in_time"]) == (
        "FAST", 100, 650.0, "0", True,
    )
    assert "20% of the affected quantity" in a["explanation"]
    assert [tier["helps"] for tier in a["tiers"]] == [False, True, True]
    assert options["B"]["actions"] == [
        f"Tell sales: SO-HIT line 10000: 100 PCS ships about 11 day(s) late (due {_day(12)}, covered {_day(23)})."
    ]
    assert options["C"]["max_days_late"] == 11 and not options["C"]["absorbable"]
    assert case["analysis"]["source"] == "rules" and case["analysis"]["recommended"] == "A"
    assert [entry["option"] for entry in case["analysis"]["ranking"]] == ["A", "B", "C"]

    url = f"/api/exceptions/{case['id']}/decision"
    assert client.post(url, json={"option": "A", "version": "0" * 64}).status_code == 409
    decided = client.post(url, json={"option": "A", "version": case["version"]})
    assert decided.status_code == 200, decided.text
    with sessions() as db:
        [approval] = db.scalars(select(Approval)).all()
        assert approval.id == decided.json()["approval_id"] and approval.status == "pending"
        dispatch = SimpleNamespace(approved_payload=approval.payload, reference="IM-1")
        assert _validated_draft(dispatch)["lines"][0]["quantity"] == 100
    client.get("/api/delay-impacts")
    assert [c["status"] for c in _cases(client)] == ["decided"]


def test_the_model_ranks_and_picks_a_tier_but_cannot_change_figures(api, monkeypatch):
    client, sessions = _delayed(api)
    seen = _model(monkeypatch, _ranking("A", "C", "B", preferred_vendor_id="BEST"))

    analyze_queued(sessions)

    [case] = _cases(client)
    assert case["analysis"]["source"] == "llm" and case["analysis"]["recommended"] == "A"
    assert [entry["option"] for entry in case["analysis"]["ranking"]] == ["A", "C", "B"]
    assert (_options(case)["A"]["vendor_id"], _options(case)["A"]["total"]) == ("BEST", 700.0)
    facts = json.loads(seen[0]["messages"][1]["content"])["facts"]
    assert facts["business_central"]["on_hand"] == "100" and facts["vendor_tiers"]
    assert {row["po_number"] for row in facts["verified_manifests"]} == {"PO-2026-1042"}
    # The preferred tier survives the check against current figures.
    decided = client.post(f"/api/exceptions/{case['id']}/decision", json={"option": "A", "version": case["version"]})
    assert decided.status_code == 200, decided.text


def test_a_preferred_vendor_gets_its_best_shipping_mode_and_capacity_is_respected(api, monkeypatch, tmp_path):
    path = tmp_path / "planning.json"
    path.write_text(json.dumps({"items": [{
        "sku": "SKU-4401", "safety_stock": 20, "currency": "EUR",
        "vendors": [
            _vendor("FAST", 6, 5),
            {**_vendor("BEST", 7, 3, delivery=30), "shipping_mode": "air"},
            {**_vendor("BEST", 7, 4), "shipping_mode": "sea"},
            {**_vendor("SMALL", 1, 1), "max_order_quantity": 50},
        ],
    }]}), encoding="utf-8")
    client, sessions = _delayed(api)
    _model(monkeypatch, _ranking("A", "C", "B", preferred_vendor_id="BEST"))

    analyze_queued(sessions)

    [case] = _cases(client)
    a = _options(case)["A"]
    assert (a["vendor_id"], a["shipping_mode"], a["total"]) == ("BEST", "sea", 700.0)
    assert "SMALL" not in [tier["vendor_id"] for tier in a["tiers"]]  # 100 are needed
    client.post(f"/api/exceptions/{case['id']}/decision", json={"option": "A", "version": case["version"]})
    with sessions() as db:
        [approval] = db.scalars(select(Approval)).all()
        assert "Ship by sea: tell the vendor" in approval.summary


def test_an_unusable_model_answer_falls_back_to_rules(api, monkeypatch):
    client, sessions = _delayed(api)
    _model(monkeypatch, _ranking("A", "A", "B"))

    analyze_queued(sessions)

    [case] = _cases(client)
    assert case["analysis"]["source"] == "rules" and case["analysis"]["recommended"] == "A"
    assert case["analysis"]["note"]


def test_a_local_shortage_offers_a_transfer(api):
    ids = {code: f"00000000-0000-4000-9000-0000000000{n:02}" for n, code in enumerate(("HAUPT", "OST"), start=1)}
    snapshot = _bc([_sale("SO-HAUPT", "SKU-4401", 190, 12)])
    snapshot["orders"][0]["lines"][0]["location_id"] = ids["HAUPT"]
    snapshot["demand"]["sales_lines"][0]["location_id"] = ids["HAUPT"]
    snapshot["demand"]["locations"] = {
        "codes": {value: code for code, value in ids.items()},
        "stock": [{"item_number": "SKU-4401", "location_code": "OST", "quantity": "100"}],
        "safety": [], "transfers": [],
        "routes": [{"from_location": "OST", "to_location": "HAUPT", "transit_days": 2}],
    }
    client, sessions = _prepare(api, snapshot)
    _track(sessions, ocean=20)
    client.get("/api/delay-impacts")

    analyze_queued(sessions)

    [case] = _cases(client)
    transfer = _options(case)["B"]
    # The company has enough; HAUPT is 90 short until the late receipt and OST can send it all.
    assert transfer["transfers"] == [
        {"from_location": "OST", "to_location": "HAUPT", "quantity": "90", "arrives": _day(2), "in_time": True},
    ]
    assert transfer["units_short_after"] == "0"
    assert case["facts"]["position"]["company_wide"] is False
    assert case["analysis"]["recommended"] == "B"


@pytest.mark.parametrize("answer,changes", [
    ({"quantity": {"value": 96, "quote": "Quantity: 96 pcs"}, "delivery_date": None}, ["price_hike"]),
    ({}, ["price_hike", "later_date"]),
])
def test_a_supplier_confirmation_with_changes_raises_an_exception(draft_order, monkeypatch, answer, changes):
    client, sessions, approval_id = draft_order
    monkeypatch.setattr(extraction_module, "complete", lambda messages, model: _model_answer(**answer))

    assert _check(client, approval_id).status_code == 201

    with sessions() as db:
        [case] = db.scalars(select(ExceptionCase)).all()
    assert (case.kind, case.item_number, case.trigger["changes"]) == ("vendor_confirmation", "1928-S", changes)
    assert case.trigger["confirmed_unit_price"] == "43.1" and case.trigger["unit_price"] == "41.5"


def test_a_partial_confirmation_buys_from_another_vendor_despite_the_open_order(draft_order, monkeypatch):
    client, sessions, approval_id = draft_order
    monkeypatch.setattr(extraction_module, "complete", lambda messages, model: _model_answer(
        quantity={"value": 40, "quote": "Quantity: 40 pcs"}, unit_price=None, delivery_date=None,
    ))
    assert _check(client, approval_id, EMAIL.replace("Quantity: 96 pcs", "Quantity: 40 pcs")).status_code == 201
    snapshot = _bc([], stock=10)
    snapshot["demand"]["items"].append({"number": "1928-S", "inventory": "10", "base_unit": "STÜCK"})
    snapshot["demand"]["sales_lines"] = [_sale("SO-9", "1928-S", 100, 20, unit="STÜCK")]
    draft = _po("21", 10000, "1928-S", 96, expected=6)
    snapshot["demand"]["unreleased_receipts"] = [{**draft, "unit_of_measure": "STÜCK", "order_number": "PO-7"}]
    with sessions() as db:
        db.query(BusinessCentralOrderSnapshot).delete()
        db.commit()
    _store_snapshot(sessions, snapshot, age=timedelta(0))

    analyze_queued(sessions)

    [case] = client.get("/api/exceptions").json()
    options = {option["key"]: option for option in case["options"]}
    # 10 in stock plus 40 confirmed cover 50 of the 100 sold; the draft itself is not counted twice.
    assert case["facts"]["position"]["units_short"] == "50"
    assert options["A"]["feasible"] and options["A"]["quantity"] == 50
    assert options["C"]["units_short_after"] == "50"


def test_a_replacement_vendor_must_be_cheaper_and_no_later_than_the_order_it_replaces():
    snapshot = _bc([])
    snapshot["demand"]["items"].append({"number": "1928-S", "inventory": "0", "base_unit": "PCS"})
    snapshot["demand"]["sales_lines"] = [_sale("SO-9", "1928-S", 96, 6)]
    trigger = {
        "po_number": "PO-7", "changes": ["price_hike"], "ordered_quantity": "96", "unit_price": "6",
        "confirmed_unit_price": "7.5", "currency": "EUR", "planned_date": _day(4),
    }

    _, options = exception_options.build(
        "vendor_confirmation", "1928-S", trigger, snapshot=OpenPurchaseOrders.model_validate(snapshot),
        planning=load_planning().items[1], impact=None, manifests=[], open_proposal=None,
        today=datetime.now(timezone.utc).date(),
    )

    switch, transfer, absorb = options
    # SLOW and FAST are cheaper but arrive after day 4.
    assert [(tier["vendor_id"], tier["helps"]) for tier in switch["tiers"]] == [
        ("SLOW", False), ("FAST", False), ("BEST", True),
    ]
    assert (switch["title"], switch["vendor_id"], switch["total"]) == ("Switch to another vendor", "BEST", 672.0)
    assert not transfer["feasible"] and absorb["added_cost"] == 144.0


@pytest.mark.parametrize("received", [0, 20])
def test_a_partial_quantity_for_already_late_orders_is_not_absorbed(received):
    snapshot = _bc([])
    snapshot["demand"]["items"].append({"number": "1928-S", "inventory": str(received), "base_unit": "PCS"})
    snapshot["demand"]["sales_lines"] = [_sale("SO-9", "1928-S", 96, 4)]
    line = {**_po("21", 10000, "1928-S", 96, expected=14), "received_quantity": str(received)}
    snapshot["orders"].append({
        "id": "00000000-0000-4000-8000-000000000009", "number": "PO-7", "status": "Open",
        "last_modified": None, "lines": [line],
    })
    trigger = {
        "po_number": "PO-7", "changes": ["partial_quantity"], "ordered_quantity": "96",
        "confirmed_quantity": "40", "unit_price": "6", "currency": "EUR", "planned_date": _day(14),
    }

    facts, options = exception_options.build(
        "vendor_confirmation", "1928-S", trigger, snapshot=OpenPurchaseOrders.model_validate(snapshot),
        planning=load_planning().items[1], impact=None, manifests=[], open_proposal=None,
        today=datetime.now(timezone.utc).date(),
    )

    # The order was already late for day 4, but 56 of its units now have no receipt at all.
    buy, _, absorb = options
    assert facts["position"]["units_short"] == "56"
    assert (absorb["max_days_late"], absorb["absorbable"]) == (None, False)
    assert (buy["quantity"], buy["units_short_after"]) == (56, "0")


def _weather(sessions, conditions):
    now = datetime.now(timezone.utc)
    with sessions() as db:
        db.add(ExternalContextLiveRun(slot=now.strftime("%H%M%S%f"), status="complete", snapshot={"sources": [{
            "source": "openweathermap", "status": "available", "observations": [{
                "kind": "weather_forecast", "location_id": "DC", "observed_at": None, "temperature_c": 4,
                "conditions": conditions, "forecast_for": now.isoformat(),
                "expires_at": (now + timedelta(hours=3)).isoformat(),
            }],
        }]}))
        db.commit()


@pytest.mark.parametrize("conditions,added,raised", [
    (["Snow"], 60, True), (["Clouds"], 60, False), (["Snow"], 5, False),
])
def test_a_demand_spike_needs_a_severe_anomaly(api, conditions, added, raised):
    _, sessions = api

    def snapshot(sales):
        data = _bc(sales)
        data["demand"]["requested_items"] = ["SKU-4401"]
        return data

    base = [_sale("SO-1", "SKU-4401", 40, 5)]
    _store_snapshot(sessions, snapshot(base), age=timedelta(minutes=10))
    with sessions() as db:
        previous = db.scalars(select(BusinessCentralOrderSnapshot)).one()
    _store_snapshot(sessions, snapshot([*base, _sale("SO-2", "SKU-4401", added, 6)]), age=timedelta(0))
    _weather(sessions, conditions)

    with sessions() as db:
        detect_demand_spikes(db, manifest_scope_from_env(), previous, get_latest(db))

    with sessions() as db:
        cases = db.scalars(select(ExceptionCase)).all()
    assert [case.kind for case in cases] == (["demand_spike"] if raised else [])
    if raised:
        analyze_queued(sessions)
        with sessions() as db:
            case = db.scalars(select(ExceptionCase)).one()
        # 100 in stock and 500 more on the way cover all 100 open units.
        options = {option["key"]: option for option in case.options}
        assert case.status == "open" and options["C"]["units_short_after"] == "0"
        assert case.analysis["ranking"][0]["option"] == "C"
