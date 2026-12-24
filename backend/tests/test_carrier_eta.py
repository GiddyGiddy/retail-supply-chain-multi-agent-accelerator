import json
from datetime import timedelta

import httpx

import src.external_context.carrier_eta as carrier_eta
import test_allocation_validation as allocation_tests
from agents.tools.business_central import BusinessCentralConfig
from src.external_context.collection import get_latest
from src.data_quality.manifests import manifest_scope_from_env
from test_delay_impact import _bc, _day, _prepare, _track

api = allocation_tests.api


def _wanted(sessions):
    with sessions() as db:
        return carrier_eta.desired_rows(db, manifest_scope_from_env(), get_latest(db))


def test_tracked_lines_get_the_carrier_date_and_a_receipt_date(api):
    client, sessions = _prepare(api, _bc([]))
    assert _wanted(sessions) == {}  # nothing is tracked yet

    _track(sessions, ocean=20, parcel=25)
    rows = _wanted(sessions)

    # Ocean dates gain the inbound days; a line on two shipments takes the later one.
    assert rows["PO-2026-1045", 10000]["proposedReceiptDate"] == _day(25)
    ocean = rows["PO-2026-1042", 10000]
    assert (ocean["carrierEta"], ocean["proposedReceiptDate"]) == (_day(20), _day(23))
    assert ocean["expiresAt"].endswith("Z")


def test_old_snapshots_write_nothing(api):
    client, sessions = _prepare(api, _bc([]))
    _track(sessions, ocean=20)
    with sessions() as db:
        snapshot = carrier_eta.latest_snapshot(db, manifest_scope_from_env())
        snapshot.fetched_at -= timedelta(days=3)
        db.commit()
    assert _wanted(sessions) is None


def test_the_table_is_made_to_match_tracking(monkeypatch):
    def row(number, receipt, identifier=None, expires="2026-12-23T18:00:00Z"):
        data = {
            "documentNumber": number, "lineNumber": 10000, "carrierEta": receipt, "proposedReceiptDate": receipt,
            "provider": "dhl", "shipmentReference": "123", "expiresAt": expires,
        }
        return {**data, "id": identifier, "@odata.etag": f"e-{identifier}"} if identifier else data

    existing = [
        row("SAME", "2027-01-05", "a", "2026-12-23T18:02:00Z"),
        row("MOVED", "2027-01-05", "b"),
        row("GONE", "2027-01-05", "c"),
    ]
    writes = []

    def handle(request):
        if "oauth2" in request.url.path:
            return httpx.Response(200, json={"access_token": "t"})
        assert "/api/inventarmind/logistics/v1.0/" in request.url.path
        if request.method == "GET":
            return httpx.Response(200, json={"value": existing})
        body = json.loads(request.content) if request.content else {}
        writes.append((request.method, request.url.path.rsplit("/", 1)[-1], request.headers.get("If-Match"),
                       body.get("proposedReceiptDate")))
        return httpx.Response(201 if request.method == "POST" else 204)

    config = BusinessCentralConfig(
        tenant_id=allocation_tests.TENANT, client_id="id", client_secret="x", company_id=allocation_tests.COMPANY,
        environment="Sandbox", writes_enabled=True,
    )
    client = carrier_eta.CarrierEtaClient(config, transport=httpx.MockTransport(handle))
    counts = client.sync({
        ("SAME", 10000): row("SAME", "2027-01-05"), ("MOVED", 10000): row("MOVED", "2027-01-09"),
        ("NEW", 10000): row("NEW", "2027-01-07"),
    })

    assert counts == {"created": 1, "updated": 1, "deleted": 1, "failed": 0}
    assert writes == [
        ("PATCH", "carrierEtas(b)", "e-b", "2027-01-09"),
        ("DELETE", "carrierEtas(c)", "e-c", None),
        ("POST", "carrierEtas", None, "2027-01-07"),
    ]
