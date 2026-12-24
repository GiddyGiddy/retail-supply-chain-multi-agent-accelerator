import json
from datetime import date

import httpx
import pytest

import agents.procurement_vendor.vendor_confirmation as extraction_module
import src.app as api_app
import test_allocation_validation as allocation_tests
from src.integrations.business_central_reader import BusinessCentralReadClient
from src.models import Approval, PurchaseOrderDispatch, PurchaseOrderDispatchAttempt, VendorConfirmationCheck
from test_business_central_reader import CLIENT, COMPANY, TENANT

api = allocation_tests.api
ORDER = "44444444-4444-4444-4444-444444444444"

EMAIL = """Dear Ms. Example,
thank you for order PO-7. We confirm item 1928-S.
Quantity: 96 pcs at EUR 4.310,00 per 100.
Minimum order quantity is 150 pieces.
Expected delivery: 12 January 2027.
A freight surcharge of EUR 25 applies."""


def _model_answer(**overrides):
    answer = {
        "item_found": True,
        "po_number": {"value": "PO-7", "quote": "order PO-7"},
        "quantity": {"value": 96, "quote": "Quantity: 96 pcs"},
        "unit_price": {"value": 4310.00, "per": 100, "quote": "EUR 4.310,00 per 100"},
        "currency": {"value": "EUR", "quote": "EUR 4.310,00"},
        "minimum_order_quantity": {"value": 150, "quote": "Minimum order quantity is 150 pieces"},
        "delivery_date": {"value": "2027-01-12", "quote": "Expected delivery: 12 January 2027"},
        "other_terms": ["A freight surcharge of EUR 25 applies", "not in the text"],
    }
    answer.update(overrides)
    return json.dumps(answer)


def test_values_without_support_in_the_text_are_rejected(monkeypatch):
    monkeypatch.setattr(extraction_module, "complete", lambda messages, model: _model_answer(
        quantity={"value": 69, "quote": "Quantity: 96 pcs"},                    # number not in quote
        delivery_date={"value": "2027-01-12", "quote": "Delivery on 12 January"},  # quote not in text
        currency={"value": "USD", "quote": "EUR 4.310,00"},
        unit_price={"value": "cheap", "quote": "EUR 4.310,00"},
    ))

    result = extraction_module.extract_confirmation(EMAIL, "1928-S")

    assert sorted(result.unverified) == ["currency", "delivery_date", "quantity", "unit_price"]
    assert set(result.values) == {"po_number", "minimum_order_quantity"}
    assert result.other_terms == ["A freight surcharge of EUR 25 applies"]
    assert extraction_module.ambiguous_date("on 01/02/2027")
    assert not extraction_module.ambiguous_date("on 01.02.2027 or 25/02/2027")


@pytest.fixture
def draft_order(api, monkeypatch):
    client, sessions = api
    for name, value in {
        "VENDOR_CONFIRMATION_ENABLED": "true", "OPENAI_API_KEY": "test", "BC_READ_ENABLED": "true",
        "BC_READ_CLIENT_ID": CLIENT, "BC_READ_CLIENT_SECRET": "x", "BC_TENANT_ID": TENANT,
        "BC_COMPANY_ID": COMPANY, "BC_ENVIRONMENT": "Sandbox",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("BC_CLIENT_ID", raising=False)
    order = {
        "number": "PO-7", "status": "Draft", "currencyCode": "EUR", "requestedReceiptDate": "2027-01-05",
        "purchaseOrderLines": [
            {"lineType": "Comment", "lineObjectNumber": "", "quantity": 0, "directUnitCost": 0},
            {"lineType": "Item", "lineObjectNumber": "1928-S", "quantity": 96, "directUnitCost": 41.5,
             "unitOfMeasureCode": "STÜCK", "expectedReceiptDate": "2027-01-06"},
        ],
    }

    def handle(request):
        if "oauth2" in request.url.path:
            return httpx.Response(200, json={"access_token": "t"})
        assert request.method == "GET" and request.url.path.endswith(f"/purchaseOrders({ORDER})")
        return httpx.Response(200, json=order)

    monkeypatch.setattr(api_app, "verify_sandbox_target", lambda *args: None)
    monkeypatch.setattr(api_app, "BusinessCentralReadClient", lambda config: BusinessCentralReadClient(
        config, transport=httpx.MockTransport(handle)
    ))
    monkeypatch.setattr(extraction_module, "complete", lambda messages, model: _model_answer())
    payload = {"sku": "1928-S", "cost_currency": "EUR", "po_draft": {"requested_delivery_date": "2027-01-05"}}
    with sessions() as db:
        approval = Approval(title="t", summary="s", status="approved", payload=payload)
        db.add(approval)
        db.flush()
        db.add(PurchaseOrderDispatch(
            approval_id=approval.id, reference=f"IM-{approval.id}", status="created", approved_by="a",
            approved_payload=payload,
        ))
        db.add(PurchaseOrderDispatchAttempt(
            approval_id=approval.id, started_by="a", outcome="created", erp_order_id=ORDER,
        ))
        db.commit()
        return client, sessions, approval.id


def test_differences_from_the_draft_order_are_flagged_and_listed_with_the_proposal(draft_order):
    client, sessions, approval_id = draft_order

    response = client.post(f"/api/approvals/{approval_id}/vendor-confirmation", json={"text": EMAIL})

    assert response.status_code == 201
    result = response.json()["result"]
    assert result["verdict"] == "differs" and result["order_number"] == "PO-7"
    found = {(item["field"], item["level"]): item for item in result["findings"]}
    # 4310 per 100 is 43.10 a piece against 41.50 on the draft.
    price = found["unit_price", "differs"]
    assert (price["ordered"], price["confirmed"]) == ("EUR 41.50", "EUR 43.10")
    assert "3.9%" in price["message"]
    assert "6 day(s) later" in found["delivery_date", "differs"]["message"]
    assert found["minimum_order_quantity", "differs"]["confirmed"] == "150"
    assert ("quantity", "ok") in found and ("other_terms", "check") in found
    [listed] = client.get("/api/approvals").json()
    assert listed["confirmation"]["result"] == result
    with sessions() as db:
        [saved] = db.query(VendorConfirmationCheck).all()
        assert "Ms. Example" not in json.dumps(saved.result)


def test_matching_confirmation_and_refused_requests(draft_order, monkeypatch):
    client, sessions, approval_id = draft_order
    url = f"/api/approvals/{approval_id}/vendor-confirmation"
    text = "Confirmed: 96 pieces 1928-S at EUR 41.50, delivery 06.01.2027."
    monkeypatch.setattr(extraction_module, "complete", lambda messages, model: json.dumps({
        "item_found": True,
        "quantity": {"value": 96, "quote": "96 pieces"},
        "unit_price": {"value": 41.5, "quote": "EUR 41.50"},
        "unit_of_measure": {"value": "pieces", "quote": "96 pieces"},
        "delivery_date": {"value": date(2027, 1, 6).isoformat(), "quote": "delivery 06.01.2027"},
    }))
    assert client.post(url, json={"text": text}).json()["result"]["verdict"] == "matches"

    monkeypatch.setattr(extraction_module, "complete", lambda messages, model: "not json")
    assert client.post(url, json={"text": text}).status_code == 502
    with sessions() as db:
        db.get(PurchaseOrderDispatch, approval_id).status = "held"
        db.commit()
    assert client.post(url, json={"text": text}).status_code == 409
    monkeypatch.setenv("VENDOR_CONFIRMATION_ENABLED", "false")
    assert client.post(url, json={"text": text}).status_code == 503
