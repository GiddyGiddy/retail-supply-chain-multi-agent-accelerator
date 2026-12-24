import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

import src.orchestrator.decision_cards as cards_module
import test_allocation_validation as allocation_tests
from src.external_context.collection import get_latest
from src.data_quality.manifests import manifest_scope_from_env
from src.models import Approval, DecisionCard
from src.procurement_vendor.purchase_order_dispatch import _validated_draft
from test_delay_impact import _bc, _day, _prepare, _sale, _track

api = allocation_tests.api


def _short_snapshot():
    snapshot = _bc([_sale("SO-HIT", "SKU-4401", 300, 12)])
    snapshot["demand"]["planning_rows"] = [{
        "number": "SKU-4401", "vendor_number": "10000", "reorder_point": "0", "safety_stock": "50",
        "minimum_order_quantity": "250", "order_multiple": "0", "last_direct_cost": "4", "lead_time_days": 7,
        "vendor_currency": "", "local_currency": "EUR", "purchased": True, "ordering_blocked": False,
    }]
    return snapshot


def _cards(client):
    response = client.get("/api/decision-cards")
    assert response.status_code == 200, response.text
    return response.json()


def test_a_card_compares_the_options_and_is_withdrawn_only_on_real_recovery(api):
    client, sessions = _prepare(api, _short_snapshot())
    _track(sessions, ocean=20)

    [card] = _cards(client)

    content = card["content"]
    assert card["status"] == "open" and card["item_number"] == "SKU-4401"
    # 100 of the 600 ordered are not on the late shipment, so 100 of the 300 sold are short.
    assert (content["short_quantity"], content["first_short_date"]) == ("100", _day(12))
    assert content["wait"] == {"covered_on": _day(23), "days_short": 11}
    # The minimum order quantity of 250 beats the shortage of 100.
    buy = content["buy"]
    assert (buy["quantity"], buy["total"], buy["in_time"], buy["helps"]) == (250, 1000.0, True, True)
    assert _cards(client)[0]["id"] == card["id"]

    _track(sessions, ocean=20, fresh=False)  # stale tracking says nothing about recovery
    assert _cards(client)[0]["status"] == "open"
    _track(sessions, ocean=5)
    assert [(c["id"], c["status"]) for c in _cards(client)] == [(card["id"], "withdrawn")]


def test_buying_creates_a_sendable_proposal_once(api):
    client, sessions = _prepare(api, _short_snapshot())
    _track(sessions, ocean=20)
    [card] = _cards(client)
    url = f"/api/decision-cards/{card['id']}/decision"

    assert client.post(url, json={"choice": "buy", "version": "0" * 64}).status_code == 409
    assert client.post(url, json={"choice": "transfer", "version": card["version"]}).status_code == 422
    decided = client.post(url, json={"choice": "buy", "version": card["version"]})

    assert decided.status_code == 200 and decided.json()["status"] == "decided"
    assert client.post(url, json={"choice": "wait", "version": card["version"]}).status_code == 409
    with sessions() as db:
        [approval] = db.scalars(select(Approval)).all()
        assert approval.id == decided.json()["approval_id"] and approval.status == "pending"
        assert approval.payload["planning_snapshot_id"]
        # The dispatcher's own checks accept the draft.
        dispatch = type("Dispatch", (), {"approved_payload": approval.payload, "reference": "IM-1"})
        assert _validated_draft(dispatch)["lines"][0]["quantity"] == 250
    # The same shortage does not come back as a new card.
    assert [c["status"] for c in _cards(client)] == ["decided"]


def test_a_bought_card_shows_freight_but_keeps_it_out_of_the_order_total(api, monkeypatch, tmp_path):
    path = tmp_path / "planning.json"
    path.write_text(json.dumps({"items": [{
        "sku": "SKU-4401", "safety_stock": 50, "currency": "EUR", "vendors": [{
            "vendor_id": "10000", "unit_cost": 4, "lead_time_days": 7, "min_order_quantity": 250,
            "delivery_cost": 20,
        }],
    }]}), encoding="utf-8")
    monkeypatch.setenv("REPLENISHMENT_PLANNING_FILE", str(path))
    client, sessions = _prepare(api, _short_snapshot())
    _track(sessions, ocean=20)
    [card] = _cards(client)

    assert card["content"]["buy"]["total"] == 1020.0
    client.post(f"/api/decision-cards/{card['id']}/decision", json={"choice": "buy", "version": card["version"]})

    with sessions() as db:
        [approval] = db.scalars(select(Approval)).all()
        assert approval.payload["total_estimated_cost"] == 1000.0
        assert "Delivery cost EUR 20.00 is not in the order total." in approval.summary


def test_expedite_needs_figures_and_an_unused_card_expires(api):
    client, sessions = _prepare(api, _short_snapshot())
    _track(sessions, ocean=20)
    [card] = _cards(client)
    url = f"/api/decision-cards/{card['id']}/decision"
    choice = {"choice": "expedite", "version": card["version"]}
    assert client.post(url, json=choice).status_code == 422

    # The card lasts no longer than the tracking behind it.
    later = datetime.now(timezone.utc) + timedelta(hours=7)
    with sessions() as db:
        cards_module.refresh(db, manifest_scope_from_env(), get_latest(db), now=later)
        assert db.get(DecisionCard, card["id"]).status == "expired"

    _track(sessions, ocean=20)
    fresh = next(c for c in _cards(client) if c["status"] == "open")
    response = client.post(f"/api/decision-cards/{fresh['id']}/decision", json={
        "choice": "expedite", "version": fresh["version"], "expedite_cost": "850.00",
        "expedite_arrival": _day(8),
    })
    assert response.json()["decision"] == {"cost": "850", "arrival": _day(8)}
