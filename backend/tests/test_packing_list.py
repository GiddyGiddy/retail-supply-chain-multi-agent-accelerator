import base64
import csv
import io
import json

import pytest

import agents.data_quality.packing_list as extraction_module
import test_allocation_validation as allocation_tests
from agents.data_quality.manifest import parse_csv
from src.data_quality.packing_list import pdf_text
from test_allocation_validation import _store_snapshot
from test_replenishment import _bc, _po_line

api = allocation_tests.api

DOCUMENT = """Packing list PL-7 for your order PO-1. Carrier: DHL, tracking 0034 0433 9357 8790 2579.
Item SKU-1   40 pcs
Item SKU-2   7 pcs
Total 47"""


def _answer(rows, **header):
    return json.dumps({
        "document_number": "PL-7", "po_number": "PO-1", "carrier_name": "DHL",
        "tracking_number": "00340433935787902579", "total_quantity": 47, "rows": rows, **header,
    })


def _row(item, quantity, quote, **extra):
    return {"item_number": item, "quantity": quantity, "unit": "pcs", "quote": quote, **extra}


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("PACKING_LIST_EXTRACTION_ENABLED", "true")
    monkeypatch.setenv("OPENAI_API_KEY", "test")


def _draft(client, monkeypatch, answer, document=DOCUMENT):
    monkeypatch.setattr(extraction_module, "complete", lambda messages, model: answer)
    response = client.post("/api/shipment-manifests/draft", json={"text": document})
    assert response.status_code == 200, response.text
    return list(csv.DictReader(io.StringIO(response.json()["csv"]))), response.json()


def test_a_draft_takes_the_line_from_the_order_and_quantities_from_the_document(api, enabled, monkeypatch):
    client, sessions = api
    _store_snapshot(sessions, _bc(open_lines=[_po_line(unit="ST")]))

    rows, body = _draft(client, monkeypatch, _answer([
        _row("SKU-1", 40, "Item SKU-1   40 pcs"), _row("SKU-2", 7, "Item SKU-2   7 pcs", po_line_no=7),
    ], ship_date="2026-12-23"), DOCUMENT + "\nShip date 23.12.2026")

    assert (rows[0]["po_line_no"], rows[0]["allocated_qty"], rows[0]["uom"]) == ("10000", "40", "ST")
    assert (rows[0]["tracker_provider"], rows[0]["master_bol_or_tracking"]) == ("dhl", "00340433935787902579")
    assert rows[0]["etd_utc"] == "2026-12-23T00:00:00Z"
    # SKU-2 is not on the order, so no line is guessed, and 7 is not a line of this order.
    assert rows[1]["po_line_no"] == "" and "no single open line for item SKU-2" in " ".join(body["warnings"])
    assert body["document_number"] == "PL-7"
    assert client.get("/api/shipment-manifests").json() == []
    # A complete row is accepted by the existing manifest parser.
    header, first = body["csv"].splitlines()[:2]
    assert parse_csv(f"{header}\n{first}\n")[0].po_line_no == 10000


def test_values_not_found_in_the_document_are_left_empty(api, enabled, monkeypatch):
    client, _ = api
    document = DOCUMENT + "\nContainer CSQU3054383, container CSQU3054384, master BOL MAEU123456789."

    rows, body = _draft(client, monkeypatch, _answer(
        [
            _row("SKU-1", 400, "Item SKU-1   40 pcs", container_number="CSQU3054383"),
            _row("SKU-9", 7, "Item SKU-2   7 pcs", container_number="CSQU3054384"),
            _row("SKU-2", 7, "an invented row"),
        ],
        master_bol="MAEU123456789", tracking_number="999999",
    ), document)

    warnings = " ".join(body["warnings"])
    assert [(row["allocated_qty"], row["item_sku"]) for row in rows] == [("", "SKU-1"), ("7", "")]
    assert [row["tracker_provider"] for row in rows] == ["terminal49", "terminal49"]
    assert "CSQU3054384 fails its check digit" in warnings and "CSQU3054383 fails" not in warnings
    assert "tracking number could not be verified" in warnings and "is not in the text" in warnings


def test_pdf_and_switch_are_checked(api, enabled, monkeypatch):
    client, _ = api
    for data, message in ((b"not a pdf", "at most 5 MB"), (b"%PDF-1.7 broken", "could not be read")):
        with pytest.raises(ValueError, match=message):
            pdf_text(base64.b64encode(data).decode())
    assert client.post("/api/shipment-manifests/draft", json={}).status_code == 422
    monkeypatch.setenv("PACKING_LIST_EXTRACTION_ENABLED", "false")
    assert client.get("/api/shipment-manifests/draft").json() == {"enabled": False}
    assert client.post("/api/shipment-manifests/draft", json={"text": DOCUMENT}).status_code == 503
