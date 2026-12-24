from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest

import src.app as api_app
import test_allocation_validation as allocation_tests
from src.allocation_sourcing.transfer_advice import advise
from src.external_context.collection import collection_scope
from src.integrations.business_central_reader import (
    LocationSnapshot, LocationStockView, OpenPurchaseOrders, SalesLineView, TransferRouteView,
)
from src.models import ExternalContextLiveRun
from test_allocation_validation import FakeResolver, _snapshot, _store_snapshot, _submit, _validate

api = allocation_tests.api
TODAY = datetime.now(timezone.utc).date()
AFTERSHIP = "0b02015fc7fd4f3c8d5490cece4d124d"


def test_spare_stock_covers_protected_orders_at_every_location_first():
    ids = {"EARLY": UUID(int=1), "LATE": UUID(int=2)}
    snapshot = LocationSnapshot.model_construct(
        codes={str(value): code for code, value in ids.items()},
        stock=[LocationStockView.model_construct(
            item_number="X", location_code="DONOR", in_transit=False, quantity=Decimal(10),
        )],
        transfers=[], safety=[], routes=[],
    )
    sales = [
        SalesLineView.model_construct(
            order_number=number, sequence=1, location_id=ids[code], quantity=Decimal(quantity),
            shipped_quantity=Decimal(0), shipment_date=date.fromisoformat(_day(due)),
        )
        for number, code, quantity, due in (("SO-WAIT", "EARLY", 8, 5), ("SO-KEY", "LATE", 7, 9))
    ]

    def offered(priority):
        found, _ = advise(
            "X", snapshot, [], set(), sales, lambda lines: ([], []), safety_default=Decimal(0),
            today=TODAY, targets=set(ids), all_short=True, priority=priority,
        )
        return {s.location_code: (str(sum(t.quantity for t in s.suggestions)), str(s.uncovered_quantity))
                for s in found}

    assert offered(None) == {"EARLY": ("8", "0"), "LATE": ("2", "5")}
    assert offered({"SO-KEY": "protect", "SO-WAIT": "can_wait"}) == {"EARLY": ("3", "5"), "LATE": ("7", "0")}


def test_two_short_locations_are_never_offered_the_same_spare_units():
    near, far = UUID(int=1), UUID(int=2)
    snapshot = LocationSnapshot.model_construct(
        codes={str(near): "NEAR", str(far): "FAR"},
        stock=[LocationStockView.model_construct(
            item_number="X", location_code="DONOR", in_transit=False, quantity=Decimal(10),
        )],
        transfers=[], safety=[],
        # The donor reaches NEAR at once and FAR only after its orders are due.
        routes=[
            TransferRouteView.model_construct(from_location="DONOR", to_location="NEAR", transit_days=1),
            TransferRouteView.model_construct(from_location="DONOR", to_location="FAR", transit_days=30),
        ],
    )

    def offered(far_due: int, near_due: int) -> dict[str, list[str]]:
        sales = [
            SalesLineView.model_construct(
                order_number=f"SO-{due}", sequence=1, location_id=location, quantity=Decimal(10),
                shipped_quantity=Decimal(0), shipment_date=date.fromisoformat(_day(due)),
            )
            for location, due in ((far, far_due), (near, near_due))
        ]
        found, _ = advise(
            "X", snapshot, [], set(), sales, lambda lines: ([], []), safety_default=Decimal(0),
            today=TODAY, targets={"NEAR", "FAR"}, all_short=True,
        )
        return {s.location_code: [str(t.quantity) for t in s.suggestions] for s in found}

    # FAR runs short first but cannot get them in time, so they go where they help.
    assert offered(far_due=5, near_due=8) == {"FAR": [], "NEAR": ["10"]}
    # In time for both, the location running short first is served.
    assert offered(far_due=40, near_due=45) == {"FAR": ["10"], "NEAR": []}


def _day(offset: int) -> str:
    return (TODAY + timedelta(days=offset)).isoformat()


def _po(line_id, sequence, item, quantity, expected=10):
    return {
        "id": f"00000000-0000-4000-8000-0000000000{line_id}", "sequence": sequence, "item_number": item,
        "item_id": None, "item_variant_id": None, "location_id": None, "unit_of_measure": "PCS",
        "quantity": str(quantity), "received_quantity": "0",
        "expected_receipt_date": None if expected is None else _day(expected), "etag": None,
    }


def _sale(order, item, quantity, due, shipped=0, unit="PCS"):
    return {
        "order_number": order, "sequence": 10000, "item_number": item, "item_variant_id": None,
        "location_id": None, "unit_of_measure": unit, "quantity": str(quantity),
        "shipped_quantity": str(shipped), "shipment_date": _day(due),
    }


def _bc(sales, stock=100, demand=True):
    header = {"status": "Open", "last_modified": None}
    orders = [
        {**header, "id": "00000000-0000-4000-8000-000000000001", "number": "PO-2026-1042", "lines": [
            _po("11", 10000, "SKU-4401", 600), _po("12", 20000, "SKU-4409", 150)]},
        {**header, "id": "00000000-0000-4000-8000-000000000002", "number": "PO-2026-1045",
         "lines": [_po("13", 10000, "SKU-9912", 50)]},
    ]
    items = [{"number": number, "inventory": str(stock), "base_unit": "PCS"}
             for number in ("SKU-4401", "SKU-4409", "SKU-9912")]
    return _snapshot(
        orders=orders, fetched_at=datetime.now(timezone.utc).isoformat(),
        demand={"items": items, "sales_lines": sales} if demand else None,
    )


def _track(sessions, *, ocean=None, parcel=None, fresh=True):
    """Store one collection run; offsets are the carrier's arrival day relative to today."""
    now = datetime.now(timezone.utc)
    sources = []
    for provider, reference, offset in (
        ("terminal49", FakeResolver.reference, ocean), ("aftership", AFTERSHIP, parcel),
    ):
        if offset is None:
            continue
        sources.append({"source": provider, "status": "available", "observations": [{
            "source": provider, "kind": "shipment_event", "shipment_provider": provider,
            "shipment_reference": reference, "event_id": None, "event_type": "ETA",
            "observed_at": now.isoformat(), "fetched_at": now.isoformat(),
            "forecast_for": f"{_day(offset)}T12:00:00+00:00", "planned_at": None, "actual_at": None,
            "delay_hours": None, "delay_status": "unavailable",
            "expires_at": (now + timedelta(hours=6 if fresh else -1)).isoformat(), "confidence": None,
        }]})
    with sessions() as db:
        db.add(ExternalContextLiveRun(slot=now.strftime("%H%M%S%f"), status="complete", snapshot={"sources": sources}))
        db.commit()


def _report(client):
    response = client.get("/api/delay-impacts")
    assert response.status_code == 200
    return response.json()


def _prepare(api, snapshot):
    client, sessions = api
    _store_snapshot(sessions, snapshot)
    _submit(client)
    _validate(client)
    return client, sessions


def test_only_the_shortfall_caused_by_the_delay_is_reported(api):
    sales = [
        _sale("SO-EARLY", "SKU-4401", 130, 5),   # 30 short even with an on-time receipt
        _sale("SO-HIT", "SKU-4401", 200, 12),    # covered on time, short when the vessel is late
        _sale("SO-LATER", "SKU-4401", 50, 30),   # after the revised arrival, so unaffected
        _sale("SO-SHIPPED", "SKU-4401", 500, 12, shipped=500),
    ]
    client, sessions = _prepare(api, _bc(sales))
    _track(sessions, ocean=20)

    report = _report(client)

    assert report["status"] == "ok" and report["inbound_buffer_days"] == 3
    item = next(item for item in report["items"] if item["item_number"] == "SKU-4401")
    assert item["at_risk"] is True
    assert item["first_short_date"] == _day(12)
    assert [(sale["order_number"], sale["short_quantity"]) for sale in item["affected_sales"]] == [("SO-HIT", "130")]
    assert item["already_short_quantity"] == "30"
    assert item["covered_again_on"] == _day(23)
    assert sum(int(line["quantity"]) for line in item["late_lines"]) == 500
    assert {(line["expected_date"], line["revised_date"]) for line in item["late_lines"]} == {(_day(10), _day(23))}


def test_late_shipment_with_enough_stock_is_listed_but_not_at_risk(api):
    client, sessions = _prepare(api, _bc([_sale("SO-1", "SKU-4409", 90, 12)]))
    _track(sessions, ocean=20)

    item = next(item for item in _report(client)["items"] if item["item_number"] == "SKU-4409")

    assert item["at_risk"] is False and item["affected_sales"] == [] and item["late_lines"]


def test_parcel_arrival_needs_no_port_buffer_and_on_time_shipments_are_silent(api):
    client, sessions = _prepare(api, _bc([_sale("SO-1", "SKU-9912", 130, 11)]))
    _track(sessions, ocean=7, parcel=11)

    report = _report(client)

    # Ocean arrives on day 10 after the buffer, exactly as BC expects; only the parcel is late.
    assert [item["item_number"] for item in report["items"]] == ["SKU-9912"]
    assert report["items"][0]["at_risk"] is False
    assert report["items"][0]["late_lines"][0]["revised_date"] == _day(11)


def test_a_local_shortage_is_covered_from_spare_stock_elsewhere(api):
    ids = {code: f"00000000-0000-4000-9000-0000000000{number:02}" for number, code in enumerate(
        ("HAUPT", "OST", "WEST"), start=1,
    )}
    snapshot = _bc([_sale("SO-HAUPT", "SKU-4409", 90, 12)])
    line = snapshot["orders"][0]["lines"][1]
    line["location_id"] = ids["HAUPT"]
    snapshot["demand"]["sales_lines"][0]["location_id"] = ids["HAUPT"]

    def stock(location, quantity, in_transit=False):
        return {"item_number": "SKU-4409", "location_code": location, "quantity": str(quantity),
                "in_transit": in_transit}

    snapshot["demand"]["locations"] = {
        "codes": {value: code for code, value in ids.items()},
        # OST keeps 20 as safety stock, WEST has no route, and goods in transit are nobody's to give.
        # Stock without a location cannot be moved by a transfer order.
        "stock": [stock("OST", 100), stock("WEST", 50), stock("TRANSIT", 500, in_transit=True), stock("", 999)],
        "safety": [{"item_number": "SKU-4409", "location_code": "OST", "safety_stock": "20"}],
        # An overdue transfer to HAUPT that never shipped must not count, but WEST still owes it.
        "transfers": [{
            "document_number": "T1", "item_number": "SKU-4409", "from_location": "WEST", "to_location": "HAUPT",
            "outstanding_quantity": "40", "in_transit_quantity": "0",
            "shipment_date": _day(-30), "receipt_date": _day(-28),
        }],
        "routes": [{"from_location": "OST", "to_location": "HAUPT", "transit_days": 3}],
    }
    client, sessions = _prepare(api, snapshot)
    _track(sessions, ocean=20)

    report = _report(client)
    item = next(item for item in report["items"] if item["item_number"] == "SKU-4409")

    # Company-wide stock covers the order, so only the location view shows the problem.
    assert item["at_risk"] is False and report["locations_checked"] is True
    [shortage] = item["local_shortages"]
    assert (shortage["location_code"], shortage["short_quantity"], shortage["uncovered_quantity"]) == ("HAUPT", "90", "0")
    assert [(s["from_location"], s["quantity"], s["in_time"], s["arrives"]) for s in shortage["suggestions"]] == [
        ("OST", "80", True, _day(3)), ("WEST", "10", None, None),
    ]


@pytest.mark.parametrize("fresh,expected", [(True, set()), (False, {"no_current_eta"})])
def test_stale_tracking_is_reported_as_unassessed_not_as_safe(api, fresh, expected):
    client, sessions = _prepare(api, _bc([]))
    _track(sessions, ocean=20, parcel=20, fresh=fresh)

    report = _report(client)

    reasons = {line["reason"] for line in report["skipped"]}
    assert reasons == expected | {"manifest_line_not_verified"}
    assert bool(report["items"]) is fresh


def test_mixed_units_and_outdated_validation_are_not_netted(api):
    client, sessions = _prepare(api, _bc([_sale("SO-1", "SKU-4401", 5, 12, unit="BOX")]))
    _track(sessions, ocean=20)
    report = _report(client)
    assert "SKU-4401" not in {item["item_number"] for item in report["items"]}
    assert "unit_not_base_unit" in {line["reason"] for line in report["skipped"]}

    _store_snapshot(sessions, _bc([]), age=timedelta(0))
    report = _report(client)
    assert report["items"] == []
    assert "not_validated_against_latest_snapshot" in {line["reason"] for line in report["skipped"]}


def test_a_new_sync_revalidates_manifests_without_a_manual_step(api, monkeypatch):
    client, sessions = _prepare(api, _bc([]))
    _track(sessions, ocean=20)
    latest = _bc([_sale("SO-1", "SKU-4401", 250, 12)])
    monkeypatch.setattr(
        api_app, "_read_sandbox_open_purchase_orders", lambda config: OpenPurchaseOrders.model_validate(latest),
    )
    monkeypatch.setattr(api_app, "_with_demand", lambda config, result, extra_items=None: result)

    assert client.post("/api/sandbox/purchase-order-snapshots").status_code == 201

    report = _report(client)
    assert "not_validated_against_latest_snapshot" not in {line["reason"] for line in report["skipped"]}
    assert report["items"][0]["at_risk"] is True


def test_missing_demand_or_snapshot_is_unavailable(api):
    client, sessions = api
    assert _report(client)["status"] == "unavailable"
    _store_snapshot(sessions, _bc([], demand=False))
    report = _report(client)
    assert report["status"] == "unavailable" and "stock or sales" in report["reason"]


def test_resolved_manifest_shipments_are_tracked_within_the_limit(api):
    client, sessions = _prepare(api, _bc([]))
    configured = {"shipments": [{"provider": "aftership", "reference": AFTERSHIP}]}
    with sessions() as db:
        assert collection_scope(db, configured)["shipments"] == [
            {"provider": "aftership", "reference": AFTERSHIP},
            {"provider": "terminal49", "reference": FakeResolver.reference},
        ]
        assert collection_scope(db, {})["shipments"]
        full = {"shipments": [{"provider": "dhl", "reference": f"REF{n:05}"} for n in range(20)]}
        assert collection_scope(db, full)["shipments"] == full["shipments"]
