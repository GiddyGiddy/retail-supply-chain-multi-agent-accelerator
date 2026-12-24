import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

import agents.data_quality.hygiene_agent as agent
import src.data_quality.hygiene as hygiene
import test_allocation_validation as allocation_tests
import test_replenishment as replenishment_tests
from agents.data_quality.resolvers import ShipmentResolver
from src.integrations.business_central_reader import (
    BusinessCentralReadClient, BusinessCentralReadConfig, DraftOrderView,
)
from src.models import (
    Approval, HygieneFinding, PurchaseOrderDispatch, PurchaseOrderDispatchAttempt, ShipmentManifestLine,
    VendorConfirmationCheck,
)
from test_allocation_validation import HEADER, _lines, _store_snapshot, _submit, _validate
from test_business_central_reader import CLIENT, COMPANY, TENANT
from test_delay_impact import _bc

api = allocation_tests.api
planning = replenishment_tests.planning
NOW = datetime.now(timezone.utc)
TODAY = date.today()


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    monkeypatch.setattr(agent, "llm_configured", lambda: False)


def _run(sessions, **sources):
    return hygiene.run(sessions, hygiene.Sources(**sources))


def _findings(sessions, kind=None):
    with sessions() as db:
        rows = db.scalars(select(HygieneFinding).order_by(HygieneFinding.created_at)).all()
    return [row for row in rows if kind is None or row.kind == kind]


def _draft(number="PO-9", idle=20, quantity=40, expected=5):
    return DraftOrderView(
        number=number, status="Draft", vendor_number="V1", last_modified=NOW - timedelta(days=idle),
        lines=[{
            "item_number": "SKU-1", "quantity": quantity, "received_quantity": 0, "unit_of_measure": "PCS",
            "expected_receipt_date": TODAY + timedelta(days=expected),
        }],
    )


def _sent_draft(sessions, number, confirmed=False):
    long_ago = NOW - timedelta(days=30)
    with sessions() as db:
        approval = Approval(title="t", summary="s", status="approved", payload={"sku": "SKU-1"})
        db.add(approval)
        db.flush()
        db.add(PurchaseOrderDispatch(
            approval_id=approval.id, reference=f"IM-{approval.id}", status="created", approved_by="a",
            approved_at=long_ago, approved_payload=approval.payload,
        ))
        db.add(PurchaseOrderDispatchAttempt(
            approval_id=approval.id, started_by="a", started_at=long_ago, outcome="created",
            erp_order_number=number,
        ))
        if confirmed:
            db.add(VendorConfirmationCheck(
                approval_id=approval.id, checked_by="a", checked_at=NOW - timedelta(days=16),
                result={"verdict": "matches"},
            ))
        db.commit()


def test_an_idle_draft_that_hides_a_shortage_is_flagged(api, planning):
    _, sessions = api
    snapshot = replenishment_tests._bc(stock="5", sales=[replenishment_tests._sale(quantity=10)])
    snapshot["demand"]["unreleased_receipts"] = [
        {**replenishment_tests._po_line(quantity=40, due=5), "order_number": "PO-9"},
    ]
    _store_snapshot(sessions, snapshot)
    _sent_draft(sessions, "PO-8", confirmed=True)

    _run(sessions, draft_orders=lambda: [_draft(), _draft("PO-8"), _draft("PO-NEW", idle=2)])

    found = {row.evidence["po_number"]: row for row in _findings(sessions)}
    assert set(found) == {"PO-9", "PO-8"}
    stale = found["PO-9"]
    # Safety stock 50 plus 10 sold: replenishment sees 15 missing with the draft and 55 without it.
    assert stale.evidence["impact"] == [
        {"item": "SKU-1", "counted_as_incoming": "40", "hidden_shortage": 40, "basis": "replenishment"},
    ]
    assert (stale.severity, stale.choice) == (2, "delete")
    assert "hides a shortage" in stale.title
    # A confirmed order waits to be released rather than deleted.
    assert found["PO-8"].choice == "release"


def test_findings_are_kept_until_gone_and_dismissals_until_something_changes(api):
    client, sessions = api
    _run(sessions, draft_orders=lambda: [_draft()])
    [finding] = _findings(sessions)

    client.post(f"/api/hygiene/{finding.id}/dismiss")
    _run(sessions, draft_orders=lambda: [_draft()])
    assert [row.status for row in _findings(sessions)] == ["dismissed"]

    _run(sessions, draft_orders=lambda: [_draft(expected=-30)])  # now overdue, so it counts again
    _run(sessions, draft_orders=lambda: [])
    assert [row.status for row in _findings(sessions)] == ["dismissed", "resolved"]


def _unit_setup(client, sessions, csv_rows, units="STK"):
    snapshot = _bc([])
    for order in snapshot["orders"]:
        for line in order["lines"]:
            line["unit_of_measure"] = units
    snapshot["orders"][1]["lines"][0]["quantity"] = "60"
    _store_snapshot(sessions, snapshot)
    manifest = _submit(client, csv=HEADER + csv_rows)
    _validate(client)
    return manifest


def test_a_synonym_unit_proposes_an_alias_only_when_it_means_the_same_everywhere(api, monkeypatch):
    client, sessions = api
    monkeypatch.setenv("ALLOCATION_UOM_ALIASES", '{"EA": "STK"}')
    _unit_setup(client, sessions, "A1,PO-2026-1042,10000,SKU-4401,,300,PCS,OCEAN,MAEU,M1,MSKU1,TERMINAL49,\n")
    same = {"SKU-4401": {"PCS": Decimal(1), "STK": Decimal(1)}}

    _run(sessions, item_units=lambda items: same)

    [finding] = _findings(sessions, "unit_mismatch")
    alias = finding.candidates[0]
    assert finding.choice == "alias"
    assert json.loads(alias["patch"]["value"]) == {"EA": "STK", "PCS": "STK"}

    # Another item where PCS and STK differ: a global alias would be wrong, so the manifest is corrected.
    other = {**same, "SKU-4409": {"PCS": Decimal(1), "STK": Decimal(6)}}
    _run(sessions, item_units=lambda items: other)
    [finding] = [row for row in _findings(sessions, "unit_mismatch") if row.status == "open"]
    assert [candidate["id"] for candidate in finding.candidates] == ["convert", "ask_supplier"]


def test_an_unknown_unit_is_converted_by_the_item_unit_that_fits_and_can_be_submitted(api):
    client, sessions = api
    # 5 CTN claimed against 60 STK ordered; the item's BOX holds 12.
    manifest = _unit_setup(client, sessions, "A1,PO-2026-1045,10000,SKU-9912,,5,CTN,PARCEL,DHL,T1,S1,AFTERSHIP,\n")

    _run(sessions, item_units=lambda items: {"SKU-9912": {"STK": Decimal(1), "BOX": Decimal(12)}})

    [finding] = _findings(sessions, "unit_mismatch")
    assert finding.choice == "convert_as_BOX"
    assert finding.candidates[0]["changes"][0]["to"] == {"allocated_qty": "60", "uom": "STK"}

    applied = client.post(f"/api/hygiene/{finding.id}/apply", json={"candidate_id": "convert_as_BOX"})

    assert applied.status_code == 200 and applied.json()["status"] == "resolved", applied.text
    revisions = {row["revision"]: row["id"] for row in client.get("/api/shipment-manifests").json()}
    assert list(revisions) == [2]
    line = _lines(client, revisions[2])["A1"]
    assert (line["status"], line["uom"], Decimal(line["allocated_qty"])) == ("verified", "STK", Decimal(60))
    # The old proposal cannot be applied twice.
    again = client.post(f"/api/hygiene/{finding.id}/apply", json={"candidate_id": "convert_as_BOX"})
    assert again.status_code == 409 and manifest != revisions[2]


def test_an_unmapped_carrier_is_mapped_from_what_aftership_already_tracks(api, monkeypatch):
    client, sessions = api
    monkeypatch.setenv("SHIPMENT_CARRIER_SLUGS", '{"UPSN": "ups"}')
    _submit(client, resolve=False,
            csv=HEADER + "A1,PO-2026-1045,10000,SKU-9912,,40,PCS,PARCEL,HLRM,99887766,S1,AFTERSHIP,\n")
    with sessions() as db:
        line = db.scalar(select(ShipmentManifestLine))
        line.resolution_status, line.resolution_reason = "unresolved", "carrier_unmapped"
        db.commit()

    _run(sessions, aftership_slugs=lambda number: {"hermes-de"})

    [finding] = _findings(sessions, "carrier_unmapped")
    best = finding.candidates[0]
    assert finding.choice == "slug_hermes-de" and "99887766" in best["basis"]
    assert json.loads(best["patch"]["value"]) == {"UPSN": "ups", "HLRM": "hermes-de"}


def test_the_model_may_only_pick_a_proposed_fix(api, monkeypatch):
    _, sessions = api
    monkeypatch.setattr(agent, "llm_configured", lambda: True)
    answers = {}

    def create(**kwargs):
        findings = json.loads(kwargs["messages"][1]["content"])["findings"]
        by_number = {f["evidence"]["po_number"]: f["id"] for f in findings}
        answers.update(by_number)
        content = json.dumps({"findings": [
            {"id": by_number["PO-1"], "choice": "chase", "explanation": "Recently confirmed by phone."},
            {"id": by_number["PO-2"], "choice": "release_and_post", "explanation": "Invented."},
        ]})
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    monkeypatch.setattr(agent, "llm_client", lambda: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))))

    _run(sessions, draft_orders=lambda: [_draft("PO-1"), _draft("PO-2")])

    found = {row.evidence["po_number"]: (row.choice, row.source) for row in _findings(sessions)}
    assert found == {"PO-1": ("chase", "llm"), "PO-2": ("delete", "rules")}
    # Unchanged findings are not sent to the model again.
    answers.clear()
    _run(sessions, draft_orders=lambda: [_draft("PO-1"), _draft("PO-2")])
    assert answers == {}


def test_a_send_left_in_review_is_reported_from_the_audit_records(api, monkeypatch):
    client, sessions = api
    _sent_draft(sessions, None)
    with sessions() as db:
        db.scalar(select(PurchaseOrderDispatch)).status = "needs_review"
        db.commit()
    monkeypatch.delenv("BC_READ_ENABLED", raising=False)

    response = client.post("/api/hygiene/run")

    assert response.status_code == 200, response.text
    body = response.json()
    assert [(row["kind"], row["severity"]) for row in body["findings"]] == [("stuck_operation", 2)]
    assert any("not configured" in note for note in body["last_run"]["report"]["unavailable"])


def test_draft_orders_and_item_units_are_read_from_business_central():
    def handle(request):
        if "oauth2" in request.url.path:
            return httpx.Response(200, json={"access_token": "t"})
        if request.url.path.endswith("/itemUnitsOfMeasure"):
            assert "/api/inventarmind/planning/v1.0/" in request.url.path
            return httpx.Response(200, json={"value": [
                {"itemNumber": "SKU-1", "code": "box", "quantityPerUnit": 12},
                {"itemNumber": "OTHER", "code": "PCS", "quantityPerUnit": 1},
            ]})
        header = {"vendorNumber": "V1", "orderDate": "2026-10-01", "lastModifiedDateTime": "2026-10-02T08:00:00Z"}
        line = replenishment_tests._line()
        return httpx.Response(200, json={"value": [
            {**replenishment_tests._order(), **header, "status": "Draft", "purchaseOrderLines": [line]},
            {**replenishment_tests._order("22222222-2222-4222-8222-222222222222"), **header, "status": "Open",
             "purchaseOrderLines": []},
        ]})

    config = BusinessCentralReadConfig(
        tenant_id=TENANT, environment="Sandbox", company_id=COMPANY, client_id=CLIENT, client_secret="x",
        enabled=True,
    )
    with BusinessCentralReadClient(config, transport=httpx.MockTransport(handle)) as client:
        [draft] = client.list_draft_orders()
        units = client.item_units({"SKU-1"})

    assert (draft.status, draft.vendor_number, draft.order_date) == ("Draft", "V1", date(2026, 10, 1))
    assert units == {"SKU-1": {"BOX": Decimal(12)}}


def test_aftership_slugs_come_from_trackings_of_that_number(monkeypatch):
    monkeypatch.setenv("AFTERSHIP_API_KEY", "key")

    def handle(request):
        assert request.method == "GET"
        return httpx.Response(200, json={"data": {"trackings": [
            {"tracking_number": "99887766", "slug": "hermes-de"}, {"tracking_number": "1", "slug": "ups"},
        ]}})

    with ShipmentResolver(transport=httpx.MockTransport(handle)) as resolver:
        assert resolver.aftership_slugs("9988 7766") == {"hermes-de"}
