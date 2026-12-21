from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from agents.external_context.manifest import ManifestSubmission, normalize
from src import auth
from src.app import app
from src.database import Base, get_db
from src.models import ShipmentManifest, ShipmentManifestLine

CSV_HEADER = (
    "allocation_id,po_number,po_line_no,item_sku,gtin,allocated_qty,uom,transport_mode,carrier_scac,"
    "master_bol_or_tracking,container_or_sscc,tracker_provider,etd_utc\n"
)
CSV_SAMPLE = CSV_HEADER + (
    "ALLOC-001,PO-2026-1042,10000,SKU-4401,4006381333931,300,PCS,OCEAN,MAEU,MAEU987654321,MSKU1234567,TERMINAL49,2026-11-18T14:00:00Z\n"
    "ALLOC-002,PO-2026-1042,10000,SKU-4401,4006381333931,200,PCS,OCEAN,MAEU,MAEU987654321,MSKU7654321,TERMINAL49,2026-11-18T14:00:00Z\n"
    "ALLOC-003,PO-2026-1042,20000,SKU-4409,4006381333948,150,PCS,OCEAN,MAEU,MAEU987654321,MSKU7654321,TERMINAL49,2026-11-18T14:00:00Z\n"
    "ALLOC-004,PO-2026-1045,10000,SKU-9912,4006381333993,40,PCS,PARCEL,DHL,00340434161094015902,0034012345000000112,AFTERSHIP,2026-11-28T09:30:00Z\n"
    "ALLOC-005,PO-2026-1045,10000,SKU-9912,4006381333993,10,PCS,PARCEL,DHL,00340434161094015909,0034012345000000113,AFTERSHIP,2026-11-28T09:30:00Z\n"
)
JSON_SAMPLE = {
    "manifest_id": "ASN-2026-88412", "supplier_code": "VEND-DE-019",
    "shipment": {"tracker_provider": "TERMINAL49", "carrier_scac": "MAEU", "master_bol": "MAEU987654321",
                 "tracking_number": None},
    "equipment_allocations": [
        {"container_number": "MSKU1234567", "seal_number": "SL-99201", "lines": [
            {"po_number": "PO-2026-1042", "po_line_no": 10000, "item_sku": "SKU-4401", "allocated_qty": 300, "uom": "PCS"},
        ]},
        {"container_number": "MSKU7654321", "seal_number": "SL-99202", "lines": [
            {"po_number": "PO-2026-1042", "po_line_no": 10000, "item_sku": "SKU-4401", "allocated_qty": 200, "uom": "PCS"},
            {"po_number": "PO-2026-1042", "po_line_no": 20000, "item_sku": "SKU-4409", "allocated_qty": 150, "uom": "PCS"},
        ]},
    ],
}
TENANT = "11111111-1111-1111-1111-111111111111"
COMPANY = "22222222-2222-2222-2222-222222222222"


def _csv(**kwargs):
    return ManifestSubmission.model_validate({
        "source_type": "supplier_asn", "source_name": "VEND-DE-019", "revision": 1,
        "manifest_id": "M-1", "csv": CSV_SAMPLE, **kwargs,
    })


def test_csv_sample_splits_one_po_line_across_containers_and_parcels():
    manifest_id, _, lines = normalize(_csv())
    assert manifest_id == "M-1" and len(lines) == 5
    ocean = [line for line in lines if line.transport_mode == "ocean"]
    assert {(line.master_bol, line.tracker_provider) for line in ocean} == {("MAEU987654321", "terminal49")}
    assert sum(line.allocated_qty for line in ocean if line.po_line_no == 10000) == Decimal("500")
    assert {line.container_number for line in ocean} == {"MSKU1234567", "MSKU7654321"}
    parcels = [line for line in lines if line.transport_mode == "parcel"]
    assert {line.tracking_number for line in parcels} == {"00340434161094015902", "00340434161094015909"}
    assert all(line.tracker_provider == "aftership" and line.master_bol is None for line in parcels)
    assert lines[0].etd.isoformat() == "2026-11-18T14:00:00+00:00"


def test_json_sample_expands_to_one_row_per_allocation():
    submission = ManifestSubmission.model_validate({
        "source_type": "supplier_asn", "source_name": "VEND-DE-019", "revision": 1, "manifest": JSON_SAMPLE,
    })
    manifest_id, supplier, lines = normalize(submission)
    assert (manifest_id, supplier, len(lines)) == ("ASN-2026-88412", "VEND-DE-019", 3)
    assert len({line.source_allocation_id for line in lines}) == 3
    assert {(line.po_line_no, line.container_number) for line in lines} == {
        (10000, "MSKU1234567"), (10000, "MSKU7654321"), (20000, "MSKU7654321"),
    }
    assert all(line.transport_mode == "ocean" and line.tracker_provider == "terminal49" for line in lines)


def test_json_parcel_shipment_uses_tracking_number_and_sscc():
    document = {**JSON_SAMPLE, "shipment": {"tracker_provider": "AFTERSHIP", "carrier_scac": "DHL",
                                            "master_bol": None, "tracking_number": "00340434161094015902"}}
    submission = ManifestSubmission.model_validate({
        "source_type": "forwarder", "source_name": "FWD", "revision": 1, "manifest": document,
    })
    lines = normalize(submission)[2]
    assert {line.tracking_number for line in lines} == {"00340434161094015902"}
    assert {line.sscc for line in lines} == {"MSKU1234567", "MSKU7654321"} and all(line.container_number is None for line in lines)


def _bad_row(old: str, new: str) -> str:
    return CSV_SAMPLE.replace(old, new, 1)


@pytest.mark.parametrize("text", [
    _bad_row(",300,PCS", ",-300,PCS"), _bad_row(",300,PCS", ",0,PCS"), _bad_row(",300,PCS", ",NaN,PCS"),
    _bad_row(",300,PCS", ",many,PCS"), _bad_row("10000,SKU-4401,4006381333931", "10000,SKU-4401,123"),
    _bad_row("OCEAN,MAEU,MAEU987654321,MSKU1234567,TERMINAL49", "OCEAN,MAEU,MAEU987654321,,TERMINAL49"),
    _bad_row("OCEAN,MAEU,MAEU987654321,MSKU1234567,TERMINAL49", "OCEAN,MAEU,MAEU987654321,MSKU1234567,AFTERSHIP"),
    _bad_row("PARCEL,DHL,00340434161094015902,0034012345000000112,AFTERSHIP",
             "PARCEL,DHL,00340434161094015902,0034012345000000112,TERMINAL49"),
    _bad_row("ALLOC-002", "ALLOC-001"), _bad_row("ALLOC-001", "ALLOC\x07-001"),
    _bad_row(",10000,SKU-4401", ",ten,SKU-4401"), _bad_row("2026-11-18T14:00:00Z", "2026-11-18T14:00:00"),
    CSV_SAMPLE.replace("gtin,", "gtin,extra,", 1), CSV_HEADER, CSV_SAMPLE + "ALLOC-009,PO-1\n",
    CSV_SAMPLE.replace("tracker_provider,", "", 1),
])
def test_malformed_manifests_are_rejected_whole(text):
    with pytest.raises(ValueError):
        normalize(_csv(csv=text))


def test_size_limit_and_submission_shape_rules():
    huge = CSV_HEADER + "".join(
        f"A{i},PO-1,10000,SKU,,1,PCS,OCEAN,MAEU,BOL1,C{i},TERMINAL49,\n" for i in range(5001)
    )
    with pytest.raises(ValueError, match="at most"):
        normalize(_csv(csv=huge))
    base = {"source_type": "supplier_asn", "source_name": "S", "revision": 1}
    for bad in (
        {**base}, {**base, "manifest_id": "M", "csv": CSV_SAMPLE, "manifest": JSON_SAMPLE},
        {**base, "csv": CSV_SAMPLE}, {**base, "manifest_id": "OTHER", "manifest": JSON_SAMPLE},
        {**base, "status": "cancelled"}, {**base, "status": "cancelled", "manifest_id": "M", "csv": CSV_SAMPLE},
        {**base, "revision": 0, "manifest_id": "M", "csv": CSV_SAMPLE},
        {**base, "source_type": "somebody", "manifest_id": "M", "csv": CSV_SAMPLE},
    ):
        with pytest.raises(ValueError):
            ManifestSubmission.model_validate(bad)


@pytest.fixture
def manifest_api(monkeypatch):
    for key, value in {"BC_TENANT_ID": TENANT, "BC_COMPANY_ID": COMPANY, "BC_ENVIRONMENT": "Sandbox"}.items():
        monkeypatch.setenv(key, value)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)

    def database():
        with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = database
    app.dependency_overrides[auth.require_approval_user] = lambda: auth.CurrentUser("approver-1")
    try:
        yield TestClient(app), sessions
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def _body(**updates):
    return {"source_type": "supplier_asn", "source_name": "VEND-DE-019", "revision": 1,
            "manifest_id": "M-1", "csv": CSV_SAMPLE, **updates}


def test_submit_stores_unverified_claims_and_lists_current_revision(manifest_api):
    client, sessions = manifest_api
    created = client.post("/api/shipment-manifests", json=_body())
    assert created.status_code == 201
    assert (created.json()["line_count"], created.json()["revision"], created.json()["duplicate"]) == (5, 1, False)
    with sessions() as db:
        manifest = db.scalar(select(ShipmentManifest))
        assert (manifest.submitted_by, manifest.tenant_id, manifest.company_id) == ("approver-1", TENANT, COMPANY)
        rows = db.scalars(select(ShipmentManifestLine)).all()
        assert len(rows) == 5 and {row.status for row in rows} == {"unverified"}
        assert sum(row.allocated_qty for row in rows if row.po_line_no == 10000 and row.po_number == "PO-2026-1042") == 500
    listed = client.get("/api/shipment-manifests").json()
    assert [(item["manifest_id"], item["revision"], item["line_count"]) for item in listed] == [("M-1", 1, 5)]


def test_resubmitting_identical_content_is_idempotent_and_formatting_does_not_matter(manifest_api):
    client, sessions = manifest_api
    assert client.post("/api/shipment-manifests", json=_body()).status_code == 201
    reordered = CSV_HEADER + "\n".join(reversed(CSV_SAMPLE.splitlines()[1:])) + "\n"
    again = client.post("/api/shipment-manifests", json=_body(csv=reordered))
    assert again.status_code == 200 and again.json()["duplicate"] is True
    with sessions() as db:
        assert len(db.scalars(select(ShipmentManifest)).all()) == 1


def test_revision_rules_replace_whole_manifests_and_never_go_backwards(manifest_api):
    client, sessions = manifest_api
    assert client.post("/api/shipment-manifests", json=_body()).status_code == 201
    changed = CSV_SAMPLE.replace(",300,PCS", ",250,PCS")
    assert client.post("/api/shipment-manifests", json=_body(csv=changed)).status_code == 409
    second = client.post("/api/shipment-manifests", json=_body(revision=2, csv=changed))
    assert second.status_code == 201
    assert client.post("/api/shipment-manifests", json=_body(revision=1)).status_code == 409
    listed = client.get("/api/shipment-manifests").json()
    assert [(item["revision"], item["line_count"]) for item in listed] == [(2, 5)]
    with sessions() as db:
        assert len(db.scalars(select(ShipmentManifest)).all()) == 2


def test_cancellation_is_explicit_and_final(manifest_api):
    client, _ = manifest_api
    assert client.post("/api/shipment-manifests", json=_body()).status_code == 201
    cancel = {"source_type": "supplier_asn", "source_name": "VEND-DE-019", "revision": 2,
              "manifest_id": "M-1", "status": "cancelled"}
    assert client.post("/api/shipment-manifests", json=cancel).status_code == 201
    assert client.get("/api/shipment-manifests").json()[0]["status"] == "cancelled"
    assert client.post("/api/shipment-manifests", json=_body(revision=3)).status_code == 409


def test_invalid_rows_store_nothing_and_do_not_echo_values(manifest_api):
    client, sessions = manifest_api
    response = client.post("/api/shipment-manifests", json=_body(csv=CSV_SAMPLE.replace(",300,PCS", ",SECRET-NOT-A-NUMBER,PCS")))
    assert response.status_code == 422 and "Row 2" in response.json()["detail"]
    assert "SECRET-NOT-A-NUMBER" not in response.text
    with sessions() as db:
        assert db.scalars(select(ShipmentManifest)).all() == []


def test_manifests_with_the_same_id_from_different_sources_are_separate(manifest_api):
    client, _ = manifest_api
    assert client.post("/api/shipment-manifests", json=_body()).status_code == 201
    assert client.post("/api/shipment-manifests", json=_body(source_name="OTHER-VENDOR")).status_code == 201
    assert len(client.get("/api/shipment-manifests").json()) == 2


def test_json_document_can_be_submitted(manifest_api):
    client, _ = manifest_api
    body = {"source_type": "forwarder", "source_name": "FWD-1", "revision": 1, "manifest": JSON_SAMPLE}
    assert client.post("/api/shipment-manifests", json=body).json()["manifest_id"] == "ASN-2026-88412"


def _t49_body(*shipments, containers=("MSKU1234567",)):
    return {
        "data": [{"id": sid, "type": "shipment", "attributes": {
            "bill_of_lading_number": bol, "normalized_number": bol, "shipping_line_scac": scac,
        }} for sid, bol, scac in shipments],
        "included": [{"type": "container", "id": f"c{i}", "attributes": {"number": number}}
                     for i, number in enumerate(containers)] + [{"type": "port", "attributes": {"number": "X"}}],
    }


T49_ID = "02b1bd6f-407c-45bb-8645-06e7ee34e7e3"
AS_ID = "0b02015fc7fd4f3c8d5490cece4d124d"


def _resolver(handler):
    import httpx

    from agents.external_context.resolvers import ShipmentResolver

    return ShipmentResolver(transport=httpx.MockTransport(handler))


def _json(body, status=200):
    import httpx

    return httpx.Response(status, json=body)


def test_terminal49_resolution_requires_exactly_one_exact_bol_and_matching_carrier(monkeypatch):
    monkeypatch.setenv("TERMINAL49_API_KEY", "t49-key")
    requests = []
    bodies = iter([
        _t49_body((T49_ID, "MAEU987654321", "MAEU"), containers=("MSKU 1234567", "MSKU7654321")),
        _t49_body(),
        _t49_body((T49_ID, "MAEU987654321", "MAEU"), ("12345678-1234-1234-1234-123456789012", "MAEU987654321", "MAEU")),
        _t49_body((T49_ID, "MAEU987654322", "MAEU")),
        _t49_body((T49_ID, "MAEU987654321", "OOLU")),
        {"unexpected": True},
    ])

    def handle(request):
        requests.append(request)
        return _json(next(bodies))

    with _resolver(handle) as resolver:
        results = [resolver.resolve("terminal49", "maeu 987654321", "MAEU") for _ in range(6)]
    assert [(r.status, r.reason) for r in results] == [
        ("resolved", "exact_match"), ("unresolved", "not_found"), ("ambiguous", "multiple_matches"),
        ("unresolved", "not_found"), ("unresolved", "carrier_mismatch"), ("error", "invalid_response"),
    ]
    assert results[0].reference == T49_ID and results[0].containers == ("MSKU1234567", "MSKU7654321")
    assert requests[0].url.params["filter[number]"] == "maeu 987654321" and requests[0].headers["Authorization"] == "Token t49-key"
    assert requests[0].method == "GET"


def test_aftership_resolution_needs_an_explicit_carrier_mapping_and_exactly_one_match(monkeypatch):
    monkeypatch.setenv("AFTERSHIP_API_KEY", "as-key")
    monkeypatch.setenv("SHIPMENT_CARRIER_SLUGS", '{"dhl": "dhl", "BAD": "not a slug!", "X": 5}')

    def tracking(slug, tracking_id=AS_ID, number="00340434161094015902"):
        return {"id": tracking_id, "tracking_number": number, "slug": slug}

    bodies = iter([
        {"data": {"trackings": [tracking("dhl")]}},
        {"data": {"trackings": []}},
        {"data": {"trackings": [tracking("ups")]}},
        {"data": {"trackings": [tracking("dhl"), tracking("dhl", "f" * 32)]}},
        {"data": {"trackings": [tracking("dhl", number="OTHER")]}},
        {"data": {}},
    ])
    requests = []

    def handle(request):
        requests.append(request)
        return _json(next(bodies))

    with _resolver(handle) as resolver:
        results = [resolver.resolve("aftership", "00340434161094015902", "DHL") for _ in range(6)]
        unmapped = resolver.resolve("aftership", "00340434161094015902", "FEDEX")
        bad_slug = resolver.resolve("aftership", "00340434161094015902", "BAD")
    assert [(r.status, r.reason) for r in results] == [
        ("resolved", "exact_match"), ("unresolved", "not_found"), ("unresolved", "carrier_mismatch"),
        ("ambiguous", "multiple_matches"), ("unresolved", "not_found"), ("error", "invalid_response"),
    ]
    assert results[0].reference == AS_ID
    assert (unmapped.status, unmapped.reason) == ("unresolved", "carrier_unmapped") == (bad_slug.status, bad_slug.reason)
    assert len(requests) == 6 and requests[0].headers["as-api-key"] == "as-key"
    assert requests[0].url.params["tracking_numbers"] == "00340434161094015902"


def test_resolver_reports_provider_failures_without_leaking_secrets(monkeypatch):
    import httpx

    monkeypatch.setenv("TERMINAL49_API_KEY", "t49-secret")
    monkeypatch.delenv("AFTERSHIP_API_KEY", raising=False)
    outcomes = iter([401, "network", "badjson"])

    def handle(request):
        outcome = next(outcomes)
        if outcome == "network":
            raise httpx.ConnectError("boom t49-secret")
        if outcome == "badjson":
            return httpx.Response(200, content=b"<html>")
        return httpx.Response(outcome, json={"detail": "t49-secret"})

    with _resolver(handle) as resolver:
        results = [resolver.resolve("terminal49", "MAEU987654321", "MAEU") for _ in range(3)]
        missing = resolver.resolve("aftership", "00340434161094015902", "DHL")
        dhl = resolver.resolve("dhl", "7777777770", "DHL")
        invalid = resolver.resolve("dhl", "bad number!", "DHL")
        unsupported = resolver.resolve("project44", "x", "y")
    assert [r.reason for r in results] == ["provider_http_401", "provider_unreachable", "invalid_response"]
    assert all(r.status == "error" and "t49-secret" not in repr(r) for r in results)
    assert missing.reason == "credentials_missing"
    assert (dhl.status, dhl.reason, dhl.reference) == ("resolved", "provider_identity", "7777777770")
    assert (invalid.reason, unsupported.reason) == ("invalid_reference", "unsupported_provider")


def test_resolving_a_manifest_records_outcomes_per_row_but_never_verifies(manifest_api, monkeypatch):
    import src.app as api_app

    client, sessions = manifest_api
    monkeypatch.setenv("TERMINAL49_API_KEY", "t49-key")
    monkeypatch.setenv("AFTERSHIP_API_KEY", "as-key")
    monkeypatch.setenv("SHIPMENT_CARRIER_SLUGS", '{"DHL": "dhl"}')
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.host == "api.terminal49.com":
            return _json(_t49_body((T49_ID, "MAEU987654321", "MAEU"), containers=("MSKU1234567",)))
        if request.url.params["tracking_numbers"] == "00340434161094015902":
            return _json({"data": {"trackings": [
                {"id": AS_ID, "tracking_number": "00340434161094015902", "slug": "dhl"}]}})
        return _json({"data": {"trackings": []}})

    monkeypatch.setattr(api_app, "ShipmentResolver", lambda: _resolver(handle))
    submitted = client.post("/api/shipment-manifests", json=_body()).json()
    response = client.post(f"/api/shipment-manifests/{submitted['id']}/resolve")
    assert response.status_code == 200
    summary = response.json()
    assert summary["lookups"] == 3 and len(requests) == 3 and summary["lines"] == 5
    assert summary["by_status"] == {"resolved": 2, "unresolved": 3}
    lines = {line["source_allocation_id"]: line for line in client.get(f"/api/shipment-manifests/{submitted['id']}/lines").json()}
    assert (lines["ALLOC-001"]["resolution_status"], lines["ALLOC-001"]["shipment_reference"]) == ("resolved", T49_ID)
    assert (lines["ALLOC-002"]["resolution_status"], lines["ALLOC-002"]["resolution_reason"], lines["ALLOC-002"]["shipment_reference"]) == (
        "unresolved", "container_not_on_shipment", None)
    assert (lines["ALLOC-004"]["resolution_status"], lines["ALLOC-004"]["shipment_reference"]) == ("resolved", AS_ID)
    assert (lines["ALLOC-005"]["resolution_status"], lines["ALLOC-005"]["resolution_reason"]) == ("unresolved", "not_found")
    assert all(line["status"] == "unverified" and line["resolved_at"] for line in lines.values())


def test_only_the_latest_active_revision_can_be_resolved(manifest_api, monkeypatch):
    import src.app as api_app

    client, _ = manifest_api
    monkeypatch.setattr(api_app, "ShipmentResolver", lambda: _resolver(lambda request: _json({"data": []})))
    first = client.post("/api/shipment-manifests", json=_body()).json()
    second = client.post("/api/shipment-manifests", json=_body(revision=2, csv=CSV_SAMPLE.replace(",300,PCS", ",250,PCS"))).json()
    assert client.post(f"/api/shipment-manifests/{first['id']}/resolve").status_code == 409
    assert client.post(f"/api/shipment-manifests/{second['id']}/resolve").status_code == 200
    assert client.post("/api/shipment-manifests/not-a-manifest/resolve").status_code == 404
    assert client.get("/api/shipment-manifests/not-a-manifest/lines").status_code == 404
    cancel = {"source_type": "supplier_asn", "source_name": "VEND-DE-019", "revision": 3,
              "manifest_id": "M-1", "status": "cancelled"}
    cancelled = client.post("/api/shipment-manifests", json=cancel).json()
    assert client.post(f"/api/shipment-manifests/{cancelled['id']}/resolve").status_code == 409


def test_too_many_lookups_are_rejected_before_any_provider_call(manifest_api, monkeypatch):
    import src.app as api_app

    client, _ = manifest_api
    calls = []
    monkeypatch.setattr(api_app, "ShipmentResolver", lambda: _resolver(lambda request: calls.append(request)))
    rows = "".join(f"A{i},PO-1,10000,SKU,,1,PCS,OCEAN,MAEU,BOL{i},C{i},TERMINAL49,\n" for i in range(51))
    submitted = client.post("/api/shipment-manifests", json=_body(csv=CSV_HEADER + rows)).json()
    response = client.post(f"/api/shipment-manifests/{submitted['id']}/resolve")
    assert response.status_code == 422 and calls == []


def test_unconfigured_business_central_company_is_reported(manifest_api, monkeypatch):
    client, _ = manifest_api
    monkeypatch.delenv("BC_COMPANY_ID")
    assert client.post("/api/shipment-manifests", json=_body()).status_code == 503
    assert client.get("/api/shipment-manifests").status_code == 503


@pytest.mark.parametrize("method", ["post", "get"])
def test_manifest_endpoints_require_the_approver_role(manifest_api, monkeypatch, method):
    from types import SimpleNamespace

    client, _ = manifest_api
    app.dependency_overrides.pop(auth.require_approval_user)
    app.dependency_overrides[auth.get_current_user] = lambda: auth.CurrentUser("reader")
    monkeypatch.setattr(auth, "settings", SimpleNamespace(auth_enabled=True))
    response = client.post("/api/shipment-manifests", json=_body()) if method == "post" else client.get("/api/shipment-manifests")
    assert response.status_code == 403
