from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import src.app as api_app
from agents.external_context.resolvers import Resolution
from src import auth
from src.app import app
from src.database import Base, get_db
from src.models import BusinessCentralOrderSnapshot, ShipmentManifestLine

TENANT = "11111111-1111-1111-1111-111111111111"
COMPANY = "22222222-2222-2222-2222-222222222222"
HEADER = (
    "allocation_id,po_number,po_line_no,item_sku,gtin,allocated_qty,uom,transport_mode,carrier_scac,"
    "master_bol_or_tracking,container_or_sscc,tracker_provider,etd_utc\n"
)
SAMPLE = HEADER + (
    "ALLOC-001,PO-2026-1042,10000,SKU-4401,,300,PCS,OCEAN,MAEU,MAEU987654321,MSKU1234567,TERMINAL49,\n"
    "ALLOC-002,PO-2026-1042,10000,SKU-4401,,200,PCS,OCEAN,MAEU,MAEU987654321,MSKU7654321,TERMINAL49,\n"
    "ALLOC-003,PO-2026-1042,20000,SKU-4409,,150,PCS,OCEAN,MAEU,MAEU987654321,MSKU7654321,TERMINAL49,\n"
    "ALLOC-004,PO-2026-1045,10000,SKU-9912,,40,PCS,PARCEL,DHL,00340434161094015902,SSCC1,AFTERSHIP,\n"
    "ALLOC-005,PO-2026-1045,10000,SKU-9912,,10,PCS,PARCEL,DHL,00340434161094015909,SSCC2,AFTERSHIP,\n"
)


def _line(line_id, sequence, item, quantity, received="0", unit="PCS"):
    return {"id": line_id, "sequence": sequence, "item_number": item, "unit_of_measure": unit,
            "quantity": str(quantity), "received_quantity": received}


def _snapshot(**overrides):
    orders = [
        {"id": "p1", "number": "PO-2026-1042", "status": "Open", "lines": [
            _line("l1", 10000, "SKU-4401", 600), _line("l2", 20000, "SKU-4409", 150)]},
        {"id": "p2", "number": "PO-2026-1045", "status": "Open", "lines": [_line("l3", 10000, "SKU-9912", 50)]},
    ]
    return {"company_id": COMPANY, "orders": orders, **overrides}


class FakeResolver:
    reference = "02b1bd6f-407c-45bb-8645-06e7ee34e7e3"

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def aftership_slugs(self, tracking_number):
        return set()

    def resolve(self, provider, key, carrier):
        if key.endswith("09"):
            return Resolution("unresolved", "not_found")
        reference = self.reference if provider == "terminal49" else "0b02015fc7fd4f3c8d5490cece4d124d"
        return Resolution("resolved", "exact_match", reference, ("MSKU1234567", "MSKU7654321"))


@pytest.fixture
def api(monkeypatch):
    for key, value in {"BC_TENANT_ID": TENANT, "BC_COMPANY_ID": COMPANY, "BC_ENVIRONMENT": "Sandbox"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("ALLOCATION_UOM_ALIASES", raising=False)
    monkeypatch.delenv("ALLOCATION_MAX_AGE_HOURS", raising=False)
    monkeypatch.setattr(api_app, "ShipmentResolver", FakeResolver)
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


def _store_snapshot(sessions, snapshot=None, age=timedelta(minutes=5)):
    with sessions() as db:
        db.add(BusinessCentralOrderSnapshot(
            tenant_id=TENANT, environment="Sandbox", company_id=COMPANY,
            fetched_at=datetime.now(timezone.utc) - age, snapshot=snapshot or _snapshot(),
        ))
        db.commit()


def _submit(client, csv=SAMPLE, manifest_id="M-1", revision=1, source="VEND", resolve=True):
    body = {"source_type": "supplier_asn", "source_name": source, "revision": revision,
            "manifest_id": manifest_id, "csv": csv}
    created = client.post("/api/shipment-manifests", json=body).json()
    if resolve:
        assert client.post(f"/api/shipment-manifests/{created['id']}/resolve").status_code == 200
    return created["id"]


def _lines(client, manifest_pk):
    return {line["source_allocation_id"]: line for line in client.get(f"/api/shipment-manifests/{manifest_pk}/lines").json()}


def _validate(client):
    response = client.post("/api/shipment-manifests/validate")
    assert response.status_code == 200
    return response.json()


def test_consistent_rows_become_verified_and_record_the_bc_line(api):
    client, sessions = api
    _store_snapshot(sessions)
    manifest = _submit(client)
    summary = _validate(client)
    lines = _lines(client, manifest)
    assert lines["ALLOC-005"]["status"] == "unverified" and lines["ALLOC-005"]["validation_reasons"] == ["shipment_unresolved"]
    assert {key: line["status"] for key, line in lines.items() if key != "ALLOC-005"} == {
        "ALLOC-001": "verified", "ALLOC-002": "verified", "ALLOC-003": "verified", "ALLOC-004": "verified"}
    assert lines["ALLOC-001"]["validation_reasons"] == [] and lines["ALLOC-001"]["bc_purchase_order_line_id"] == "l1"
    assert summary["by_status"] == {"verified": 4, "unverified": 1} and summary["by_reason"] == {"shipment_unresolved": 1}


@pytest.mark.parametrize("change,reason,affected", [
    (lambda s: s["orders"][0]["lines"][0].update(quantity="400"), "over_allocated", {"ALLOC-001", "ALLOC-002"}),
    (lambda s: s["orders"][0]["lines"][0].update(unit_of_measure="STK"), "unit_mismatch", {"ALLOC-001", "ALLOC-002"}),
    (lambda s: s["orders"][0]["lines"][0].update(unit_of_measure=None), "unit_unknown", {"ALLOC-001", "ALLOC-002"}),
    (lambda s: s["orders"][0]["lines"][0].update(item_number="OTHER"), "item_mismatch", {"ALLOC-001", "ALLOC-002"}),
    (lambda s: s["orders"][0]["lines"][0].update(received_quantity="600"), "line_fully_received", {"ALLOC-001", "ALLOC-002"}),
    (lambda s: s["orders"][0]["lines"][0].update(quantity="many"), "bc_quantity_invalid", {"ALLOC-001", "ALLOC-002"}),
    (lambda s: s["orders"][0]["lines"].pop(0), "po_line_not_found", {"ALLOC-001", "ALLOC-002"}),
    (lambda s: s["orders"].pop(0), "po_line_not_found", {"ALLOC-001", "ALLOC-002", "ALLOC-003"}),
    (lambda s: s["orders"][0]["lines"][0].pop("sequence"), "po_line_not_found", {"ALLOC-001", "ALLOC-002"}),
    (lambda s: s["orders"][0]["lines"].append(_line("dup", 10000, "SKU-4401", 600)), "po_line_not_found", {"ALLOC-001", "ALLOC-002"}),
])
def test_each_bc_check_blocks_only_the_rows_it_affects(api, change, reason, affected):
    client, sessions = api
    snapshot = _snapshot()
    change(snapshot)
    _store_snapshot(sessions, snapshot)
    manifest = _submit(client)
    _validate(client)
    lines = _lines(client, manifest)
    blocked = {key for key, line in lines.items() if reason in (line["validation_reasons"] or [])}
    assert blocked == affected
    assert all(lines[key]["status"] == "unverified" for key in affected)
    assert lines["ALLOC-004"]["status"] == "verified" or reason == "po_line_not_found"


def test_explicit_unit_aliases_allow_a_match_without_converting_quantities(api, monkeypatch):
    client, sessions = api
    snapshot = _snapshot()
    for order in snapshot["orders"]:
        for line in order["lines"]:
            line["unit_of_measure"] = "STK"
    _store_snapshot(sessions, snapshot)
    manifest = _submit(client)
    _validate(client)
    assert _lines(client, manifest)["ALLOC-001"]["validation_reasons"] == ["unit_mismatch"]
    monkeypatch.setenv("ALLOCATION_UOM_ALIASES", '{"pcs": "stk"}')
    _validate(client)
    assert _lines(client, manifest)["ALLOC-001"]["status"] == "verified"


def test_quantity_limit_counts_allocations_from_every_current_manifest(api):
    client, sessions = api
    _store_snapshot(sessions)
    first = _submit(client, SAMPLE, "M-1", source="VEND-A")
    other_csv = HEADER + "B-1,PO-2026-1042,10000,SKU-4401,,200,PCS,OCEAN,MAEU,MAEU987654321,MSKU1234567,TERMINAL49,\n"
    second = _submit(client, other_csv, "M-2", source="VEND-B")
    _validate(client)
    assert _lines(client, first)["ALLOC-001"]["validation_reasons"] == ["over_allocated"]
    assert _lines(client, second)["B-1"]["validation_reasons"] == ["over_allocated"]
    assert _lines(client, first)["ALLOC-003"]["status"] == "verified"


def test_missing_or_stale_snapshot_and_stale_resolution_keep_rows_unverified(api):
    client, sessions = api
    manifest = _submit(client)
    summary = _validate(client)
    assert summary["snapshot_id"] is None
    assert "bc_snapshot_unavailable_or_stale" in _lines(client, manifest)["ALLOC-001"]["validation_reasons"]
    _store_snapshot(sessions, age=timedelta(hours=30))
    _validate(client)
    assert "bc_snapshot_unavailable_or_stale" in _lines(client, manifest)["ALLOC-001"]["validation_reasons"]
    with sessions() as db:
        db.query(BusinessCentralOrderSnapshot).delete()
        db.commit()
    _store_snapshot(sessions)
    with sessions() as db:
        for line in db.scalars(select(ShipmentManifestLine)):
            line.resolved_at = datetime.now(timezone.utc) - timedelta(hours=30)
        db.commit()
    _validate(client)
    assert "resolution_stale" in _lines(client, manifest)["ALLOC-001"]["validation_reasons"]
    assert _lines(client, manifest)["ALLOC-001"]["status"] == "unverified"


def test_newer_revision_and_cancellation_demote_older_verified_rows_immediately(api):
    client, sessions = api
    _store_snapshot(sessions)
    first = _submit(client)
    _validate(client)
    assert _lines(client, first)["ALLOC-001"]["status"] == "verified"
    second = _submit(client, SAMPLE.replace(",300,PCS", ",250,PCS"), revision=2, resolve=False)
    old = _lines(client, first)["ALLOC-001"]
    assert (old["status"], old["validation_reasons"]) == ("unverified", ["manifest_not_current"])
    assert _lines(client, second)["ALLOC-001"]["status"] == "unverified"
    resolved = client.post(f"/api/shipment-manifests/{second}/resolve")
    assert resolved.status_code == 200
    _validate(client)
    assert _lines(client, second)["ALLOC-001"]["status"] == "verified"
    cancel = {"source_type": "supplier_asn", "source_name": "VEND", "revision": 3, "manifest_id": "M-1", "status": "cancelled"}
    assert client.post("/api/shipment-manifests", json=cancel).status_code == 201
    assert _lines(client, second)["ALLOC-001"]["status"] == "unverified"
    summary = _validate(client)
    assert summary["manifests"] == 0 and summary["lines"] == 0


def test_resolving_again_requires_revalidation(api):
    client, sessions = api
    _store_snapshot(sessions)
    manifest = _submit(client)
    _validate(client)
    assert _lines(client, manifest)["ALLOC-001"]["status"] == "verified"
    assert client.post(f"/api/shipment-manifests/{manifest}/resolve").status_code == 200
    line = _lines(client, manifest)["ALLOC-001"]
    assert (line["status"], line["validation_reasons"]) == ("unverified", ["revalidation_required"])


def test_validation_requires_approver_and_company_configuration(api, monkeypatch):
    client, _ = api
    monkeypatch.delenv("BC_TENANT_ID")
    assert client.post("/api/shipment-manifests/validate").status_code == 503
    monkeypatch.setenv("BC_TENANT_ID", TENANT)
    app.dependency_overrides.pop(auth.require_approval_user)
    app.dependency_overrides[auth.get_current_user] = lambda: auth.CurrentUser("reader")
    monkeypatch.setattr(auth, "settings", SimpleNamespace(auth_enabled=True))
    assert client.post("/api/shipment-manifests/validate").status_code == 403
