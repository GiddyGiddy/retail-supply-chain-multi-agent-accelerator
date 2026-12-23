from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src import auth
from src.app import app
import src.app as api_app
from src.database import Base, get_db
from src.integrations.business_central_reader import (
    BusinessCentralReadClient,
    BusinessCentralReadConfig,
    BusinessCentralReadConfigError,
    BusinessCentralReadError,
    OpenPurchaseOrders,
)
from src.sandbox_target import SandboxVerificationError
from src.models import BusinessCentralOrderSnapshot

TENANT = "11111111-1111-1111-1111-111111111111"
COMPANY = "22222222-2222-2222-2222-222222222222"
CLIENT = "33333333-3333-3333-3333-333333333333"
PO = "44444444-4444-4444-4444-444444444444"
LINE1 = "55555555-5555-5555-5555-555555555555"
LINE2 = "66666666-6666-6666-6666-666666666666"
LOCATION = "77777777-7777-7777-7777-777777777777"


def _config(**kwargs):
    return BusinessCentralReadConfig(**{
        "tenant_id": TENANT, "company_id": COMPANY, "environment": "Sandbox",
        "client_id": CLIENT, "client_secret": "reader-secret", "enabled": True,
        **kwargs,
    })


def _order(order_id=PO, status="Open", fully_received=False):
    return {
        "id": order_id, "number": "PO-123", "status": status, "fullyReceived": fully_received,
        "lastModifiedDateTime": "2026-01-01T10:00:00Z", "@odata.etag": 'W/"header-1"',
    }


def _line(line_id=LINE1, **overrides):
    return {
        "id": line_id, "documentId": PO, "sequence": 10000, "lineType": "Item", "lineObjectNumber": "SKU-1",
        "quantity": "10.5", "receivedQuantity": "4.25", "unitOfMeasureCode": "PCS",
        "locationId": LOCATION, "expectedReceiptDate": "2026-02-01", "@odata.etag": 'W/"1"',
        **overrides,
    }


def test_paginated_orders_and_lines_preserve_partial_receipts_without_writes(monkeypatch):
    monkeypatch.delenv("BC_CLIENT_ID", raising=False)
    calls = []

    def handle(request):
        calls.append(request)
        if "oauth2" in request.url.path:
            return httpx.Response(200, json={"access_token": "reader-token"})
        assert request.method == "GET"
        assert request.headers["Authorization"] == "Bearer reader-token"
        if request.url.path.endswith("/purchaseOrders"):
            if request.url.params.get("page") == "2":
                return httpx.Response(200, json={"value": [_order("88888888-8888-8888-8888-888888888888")]})
            return httpx.Response(200, json={
                # The header flag is unreliable, so lines with an open quantity are kept regardless.
                "value": [_order(fully_received=True), _order("99999999-9999-9999-9999-999999999999", status="Draft")],
                "@odata.nextLink": str(request.url.copy_add_param("page", "2")),
            })
        if "88888888" in request.url.path:
            return httpx.Response(200, json={"value": [
                _line(documentId="88888888-8888-8888-8888-888888888888", quantity="5", receivedQuantity="5"),
            ]})
        if request.url.path.endswith("/purchaseOrderLines"):
            if request.url.params.get("page") == "2":
                return httpx.Response(200, json={"value": [_line(LINE2, lineObjectNumber="SKU-2")]})
            return httpx.Response(200, json={
                "value": [_line(), {"lineType": "Comment"}],
                "@odata.nextLink": str(request.url.copy_add_param("page", "2")),
            })
        raise AssertionError("Unexpected BC endpoint")

    with BusinessCentralReadClient(_config(), transport=httpx.MockTransport(handle)) as client:
        result = client.list_open_item_orders()
    assert str(result.company_id) == COMPANY
    assert len(result.orders) == 1
    assert result.orders[0].etag == 'W/"header-1"'
    assert [line.item_number for line in result.orders[0].lines] == ["SKU-1", "SKU-2"]
    first = result.orders[0].lines[0]
    assert first.sequence == 10000
    assert first.quantity == Decimal("10.5") and first.received_quantity == Decimal("4.25")
    assert str(first.location_id) == LOCATION and first.expected_receipt_date == date(2026, 2, 1)
    assert first.etag == 'W/"1"'
    assert [call.method for call in calls] == ["POST", "GET", "GET", "GET", "GET", "GET"]
    assert calls[0].url.host == "login.microsoftonline.com"
    assert "buyFromAddressLine1" not in calls[1].url.params["$select"]


@pytest.mark.parametrize("next_link", [
    "https://evil.example/steal",
    "https://api.businesscentral.dynamics.com/other",
    "?page=1",
])
def test_unsafe_or_repeated_pagination_fails_without_sending_credentials_elsewhere(monkeypatch, next_link):
    monkeypatch.delenv("BC_CLIENT_ID", raising=False)
    calls = []

    def handle(request):
        calls.append(request)
        if "oauth2" in request.url.path:
            return httpx.Response(200, json={"access_token": "reader-token"})
        return httpx.Response(200, json={"value": [], "@odata.nextLink": next_link})

    with BusinessCentralReadClient(_config(), transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(BusinessCentralReadError, match="pagination"):
            client.list_open_item_orders()
    assert all(call.url.host in {"api.businesscentral.dynamics.com", "login.microsoftonline.com"} for call in calls)


def test_line_without_number_cannot_be_joined_and_fails_the_read(monkeypatch):
    monkeypatch.delenv("BC_CLIENT_ID", raising=False)
    line = _line()
    del line["sequence"]

    def handle(request):
        if "oauth2" in request.url.path:
            return httpx.Response(200, json={"access_token": "reader-token"})
        if request.url.path.endswith("/purchaseOrders"):
            return httpx.Response(200, json={"value": [_order()]})
        return httpx.Response(200, json={"value": [line]})

    with BusinessCentralReadClient(_config(), transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(BusinessCentralReadError, match="invalid"):
            client.list_open_item_orders()


def test_mismatched_line_does_not_return_partial_results(monkeypatch):
    monkeypatch.delenv("BC_CLIENT_ID", raising=False)

    def handle(request):
        if "oauth2" in request.url.path:
            return httpx.Response(200, json={"access_token": "reader-token"})
        if request.url.path.endswith("/purchaseOrders"):
            return httpx.Response(200, json={"value": [_order()]})
        return httpx.Response(200, json={"value": [_line(documentId=LINE2)]})

    with BusinessCentralReadClient(_config(), transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(BusinessCentralReadError, match="ambiguous"):
            client.list_open_item_orders()


def test_failed_line_page_does_not_return_partial_results_or_credentials(monkeypatch):
    monkeypatch.delenv("BC_CLIENT_ID", raising=False)

    def handle(request):
        if "oauth2" in request.url.path:
            return httpx.Response(200, json={"access_token": "reader-token"})
        if request.url.path.endswith("/purchaseOrders"):
            return httpx.Response(200, json={"value": [_order()]})
        if request.url.params.get("page") == "2":
            return httpx.Response(403, json={"error": "reader-token"})
        return httpx.Response(200, json={
            "value": [_line()], "@odata.nextLink": str(request.url.copy_add_param("page", "2")),
        })

    with BusinessCentralReadClient(_config(), transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(BusinessCentralReadError) as error:
            client.list_open_item_orders()
    assert "reader-token" not in str(error.value)
    assert "reader-secret" not in str(error.value)


def test_reader_disabled_and_write_identity_reuse_are_rejected(monkeypatch):
    monkeypatch.setenv("BC_CLIENT_ID", CLIENT)
    with pytest.raises(BusinessCentralReadConfigError, match="disabled"):
        _config(enabled=False).validate()
    with pytest.raises(BusinessCentralReadConfigError, match="differ"):
        _config().validate()


def test_reader_and_verifier_use_the_opt_in_system_certificate_store(monkeypatch):
    import ssl

    from src import sandbox_target

    captured = []
    real_client = httpx.Client

    def spy(*args, **kwargs):
        captured.append(kwargs.get("verify"))
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", spy)
    monkeypatch.delenv("BC_CLIENT_ID", raising=False)
    monkeypatch.delenv("EXTERNAL_CONTEXT_SYSTEM_CA_STORE", raising=False)
    with BusinessCentralReadClient(_config()):
        pass
    assert captured == [True]
    monkeypatch.setenv("EXTERNAL_CONTEXT_SYSTEM_CA_STORE", "true")
    with BusinessCentralReadClient(_config()):
        pass
    assert isinstance(captured[1], ssl.SSLContext) and captured[1].verify_mode == ssl.CERT_REQUIRED
    with pytest.raises(SandboxVerificationError):
        sandbox_target.verify_sandbox_target(
            SimpleNamespace(
                tenant_id=sandbox_target.EXPECTED_TENANT_ID, environment=sandbox_target.EXPECTED_ENVIRONMENT,
                company_id=sandbox_target.EXPECTED_COMPANY_ID, client_id=CLIENT,
            ),
            sandbox_target.SandboxVerifierCredentials(
                "44444444-4444-4444-4444-444444444444", "x",
            ),
            transport=httpx.MockTransport(lambda request: httpx.Response(500)),
        )
    assert isinstance(captured[-1], ssl.SSLContext)


def test_sandbox_endpoint_is_disabled_without_configuration(monkeypatch):
    monkeypatch.delenv("BC_READ_ENABLED", raising=False)
    app.dependency_overrides[auth.require_approval_user] = lambda: auth.CurrentUser("approver")
    try:
        response = TestClient(app).get("/api/sandbox/open-purchase-orders")
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 503
    assert "disabled" in response.json()["detail"]


def test_sandbox_endpoint_requires_approver_when_auth_enabled(monkeypatch):
    monkeypatch.setattr(auth, "settings", SimpleNamespace(auth_enabled=True))
    app.dependency_overrides[auth.get_current_user] = lambda: auth.CurrentUser("reader")
    try:
        response = TestClient(app).get("/api/sandbox/open-purchase-orders")
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 403


def test_lines_expanded_with_their_order_need_no_further_requests_unless_paged(monkeypatch):
    monkeypatch.delenv("BC_CLIENT_ID", raising=False)
    paged = "88888888-8888-8888-8888-888888888888"
    requested = []

    def handle(request):
        path = request.url.path
        if "oauth2" in path:
            return httpx.Response(200, json={"access_token": "t"})
        requested.append(path.rsplit("/", 1)[-1])
        if path.endswith("/purchaseOrders"):
            assert request.url.params["$expand"].startswith("purchaseOrderLines($select=")
            return httpx.Response(200, json={"value": [
                {**_order(), "purchaseOrderLines": [_line()]},
                {**_order(paged), "purchaseOrderLines": [_line(LINE2, documentId=paged)],
                 "purchaseOrderLines@odata.nextLink": "more"},
            ]})
        return httpx.Response(200, json={"value": [
            _line(LINE2, documentId=paged), _line(LINE1, documentId=paged, sequence=20000),
        ]})

    with BusinessCentralReadClient(_config(), transport=httpx.MockTransport(handle)) as client:
        result = client.list_open_item_orders()

    assert requested == ["purchaseOrders", "purchaseOrderLines"]
    assert [len(order.lines) for order in result.orders] == [1, 2]


def test_location_data_is_read_when_enabled_and_its_failure_keeps_the_rest(monkeypatch):
    monkeypatch.delenv("BC_CLIENT_ID", raising=False)
    place = "99999999-9999-9999-9999-999999999999"
    published = True

    def handle(request):
        path = request.url.path
        if "oauth2" in path:
            return httpx.Response(200, json={"access_token": "t"})
        name = path.rsplit("/", 1)[-1]
        if name == "items":
            return httpx.Response(200, json={"value": [{"number": "SKU-1", "inventory": 5}]})
        if name == "locations":
            return httpx.Response(200, json={"value": [{"id": place, "code": "OST"}]})
        if name == "locationStocks":
            if not published:
                return httpx.Response(404, json={})
            assert "/api/inventarmind/planning/" in path and "$select" not in request.url.params
            return httpx.Response(200, json={"value": [
                {"itemNumber": "SKU-1", "locationCode": "OST", "quantity": 5, "inTransit": False},
                {"itemNumber": "OTHER", "locationCode": "OST", "quantity": 9, "inTransit": False},
            ]})
        return httpx.Response(200, json={"value": []})

    def read():
        with BusinessCentralReadClient(
            _config(location_planning=True), transport=httpx.MockTransport(handle)
        ) as client:
            return client.read_demand({"SKU-1"})

    demand = read()
    assert demand.locations.codes == {place: "OST"}
    assert [(row.item_number, row.location_code) for row in demand.locations.stock] == [("SKU-1", "OST")]
    published = False
    demand = read()
    assert demand.locations is None and demand.locations_error and demand.items


def _configure_endpoint(monkeypatch):
    for key, value in {
        "BC_READ_ENABLED": "true", "BC_READ_CLIENT_ID": CLIENT,
        "BC_READ_CLIENT_SECRET": "reader-secret", "BC_TENANT_ID": TENANT,
        "BC_COMPANY_ID": COMPANY, "BC_ENVIRONMENT": "Sandbox",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("BC_CLIENT_ID", raising=False)


def test_sandbox_endpoint_verifies_target_before_reading(monkeypatch):
    _configure_endpoint(monkeypatch)
    calls = []

    def reject_target(*args):
        calls.append("verify")
        raise SandboxVerificationError("Target is not an active sandbox")

    monkeypatch.setattr(api_app, "verify_sandbox_target", reject_target)
    monkeypatch.setattr(api_app, "BusinessCentralReadClient", lambda *args: calls.append("read"))
    app.dependency_overrides[auth.require_approval_user] = lambda: auth.CurrentUser("approver")
    try:
        response = TestClient(app).get("/api/sandbox/open-purchase-orders")
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 503
    assert calls == ["verify"]


def test_sandbox_endpoint_returns_verified_read_result(monkeypatch):
    _configure_endpoint(monkeypatch)
    calls = []

    def verify(*args):
        calls.append("verify")

    class Reader:
        def __init__(self, config):
            calls.append("reader")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def list_open_item_orders(self):
            calls.append("read")
            return OpenPurchaseOrders(
                company_id=COMPANY, fetched_at=datetime.now(timezone.utc), orders=[],
            )

    monkeypatch.setattr(api_app, "verify_sandbox_target", verify)
    monkeypatch.setattr(api_app, "BusinessCentralReadClient", Reader)
    app.dependency_overrides[auth.require_approval_user] = lambda: auth.CurrentUser("approver")
    try:
        response = TestClient(app).get("/api/sandbox/open-purchase-orders")
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 200 and response.json()["orders"] == []
    assert calls == ["verify", "reader", "read"]


def test_sandbox_endpoint_serializes_partial_receipt(monkeypatch):
    _configure_endpoint(monkeypatch)

    def handle(request):
        if "oauth2" in request.url.path:
            return httpx.Response(200, json={"access_token": "reader-token"})
        if request.url.path.endswith("/purchaseOrders"):
            return httpx.Response(200, json={"value": [_order()]})
        return httpx.Response(200, json={"value": [_line()]})

    monkeypatch.setattr(api_app, "verify_sandbox_target", lambda *args: None)
    monkeypatch.setattr(api_app, "BusinessCentralReadClient", lambda config: BusinessCentralReadClient(
        config, transport=httpx.MockTransport(handle)
    ))
    app.dependency_overrides[auth.require_approval_user] = lambda: auth.CurrentUser("approver")
    try:
        response = TestClient(app).get("/api/sandbox/open-purchase-orders")
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 200
    result = response.json()
    assert result["company_id"] == COMPANY
    line = result["orders"][0]["lines"][0]
    assert line["quantity"] == "10.5" and line["received_quantity"] == "4.25"
    assert line["expected_receipt_date"] == "2026-02-01"


@pytest.fixture
def snapshot_api(monkeypatch):
    _configure_endpoint(monkeypatch)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)

    def database():
        with sessions() as db:
            yield db

    monkeypatch.setattr(api_app, "verify_sandbox_target", lambda *args: None)
    app.dependency_overrides[get_db] = database
    app.dependency_overrides[auth.require_approval_user] = lambda: auth.CurrentUser("approver")
    try:
        yield TestClient(app), sessions
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_demand_read_keeps_only_unshipped_lines_for_open_po_items(monkeypatch):
    monkeypatch.delenv("BC_CLIENT_ID", raising=False)

    def sale(item, quantity, shipped):
        return {"documentId": PO, "sequence": 10000, "lineType": "Item", "lineObjectNumber": item,
                "quantity": quantity, "shippedQuantity": shipped, "unitOfMeasureCode": "PCS",
                "shipmentDate": "2026-02-01"}

    def handle(request):
        if "oauth2" in request.url.path:
            return httpx.Response(200, json={"access_token": "reader-token"})
        assert request.method == "GET"
        if request.url.path.endswith("/items"):
            return httpx.Response(200, json={"value": [
                {"number": "SKU-1", "inventory": 7, "baseUnitOfMeasureCode": "PCS"},
                {"number": "OTHER", "inventory": 1},
            ]})
        if request.url.path.endswith("/purchaseOrders"):
            # As in a real sandbox, unreleased orders claim to be fully received or shipped.
            return httpx.Response(200, json={"value": [
                _order(status="Draft", fully_received=True), _order(LINE1, status="Open"),
            ]})
        if request.url.path.endswith(f"/purchaseOrders({PO})/purchaseOrderLines"):
            return httpx.Response(200, json={"value": [
                _line(), _line(LINE2, lineObjectNumber="OTHER"),
                _line(LOCATION, quantity="5", receivedQuantity="5"),
            ]})
        if request.url.path.endswith("/salesOrders"):
            return httpx.Response(200, json={"value": [{"id": PO, "number": "SO-1", "fullyShipped": True}]})
        assert request.url.path.endswith(f"/salesOrders({PO})/salesOrderLines")
        return httpx.Response(200, json={"value": [
            sale("SKU-1", 10, 4), sale("SKU-1", 3, 3), sale("OTHER", 5, 0), {"lineType": "Comment"},
        ]})

    with BusinessCentralReadClient(_config(), transport=httpx.MockTransport(handle)) as client:
        demand = client.read_demand({"SKU-1"})
    assert demand.requested_items == ["SKU-1"]
    assert [(line.item_number, line.quantity) for line in demand.unreleased_receipts] == [("SKU-1", Decimal("10.5"))]
    assert [(item.number, item.inventory) for item in demand.items] == [("SKU-1", Decimal("7"))]
    assert [(line.order_number, line.quantity, line.shipped_quantity) for line in demand.sales_lines] == [
        ("SO-1", Decimal("10"), Decimal("4")),
    ]


def test_planning_page_adds_planned_items_to_the_demand_read(monkeypatch):
    monkeypatch.delenv("BC_CLIENT_ID", raising=False)

    def card(number, vendor="V1", safety=5):
        return {
            "number": number, "vendorNumber": vendor, "reorderPoint": 0, "safetyStockQuantity": safety,
            "minimumOrderQuantity": 0, "orderMultiple": 0, "lastDirectCost": 2.5, "leadTimeDays": 7,
            "vendorCurrencyCode": "", "localCurrencyCode": "EUR", "purchased": True, "orderingBlocked": False,
        }

    def handle(request):
        if "oauth2" in request.url.path:
            return httpx.Response(200, json={"access_token": "reader-token"})
        assert request.method == "GET"
        if request.url.path.endswith("/itemPlanningParameters"):
            assert "/api/inventarmind/planning/v1.0/companies(" in request.url.path
            return httpx.Response(200, json={"value": [card("SKU-9"), card("UNPLANNED", safety=0)]})
        if request.url.path.endswith("/items"):
            return httpx.Response(200, json={"value": [{"number": "SKU-9", "inventory": 1}]})
        return httpx.Response(200, json={"value": []})

    with BusinessCentralReadClient(_config(planning_api=True), transport=httpx.MockTransport(handle)) as client:
        demand = client.read_demand(set())
    assert demand.requested_items == ["SKU-9"]
    assert [row.number for row in demand.planning_rows] == ["SKU-9"]
    assert [item.number for item in demand.items] == ["SKU-9"]


def test_failed_demand_read_still_saves_purchase_lines(snapshot_api, monkeypatch):
    client, _ = snapshot_api

    def handle(request):
        if "oauth2" in request.url.path:
            return httpx.Response(200, json={"access_token": "reader-token"})
        if request.url.path.endswith("/purchaseOrders"):
            return httpx.Response(200, json={"value": [_order()]})
        if request.url.path.endswith("/purchaseOrderLines"):
            return httpx.Response(200, json={"value": [_line()]})
        return httpx.Response(403)

    monkeypatch.setattr(api_app, "BusinessCentralReadClient", lambda config: BusinessCentralReadClient(
        config, transport=httpx.MockTransport(handle)
    ))
    response = client.post("/api/sandbox/purchase-order-snapshots")
    assert response.status_code == 201
    result = response.json()
    assert result["orders"] and result["demand"] is None
    assert result["demand_error"] == "Business Central read request failed"


def test_sync_persists_complete_snapshot_with_versions_and_is_scoped(snapshot_api, monkeypatch):
    client, sessions = snapshot_api

    def handle(request):
        if "oauth2" in request.url.path:
            return httpx.Response(200, json={"access_token": "reader-token"})
        if request.url.path.endswith("/purchaseOrders"):
            return httpx.Response(200, json={"value": [_order()]})
        return httpx.Response(200, json={"value": [_line()]})

    monkeypatch.setattr(api_app, "BusinessCentralReadClient", lambda config: BusinessCentralReadClient(
        config, transport=httpx.MockTransport(handle)
    ))
    assert client.get("/api/sandbox/purchase-order-snapshots/latest").status_code == 404
    response = client.post("/api/sandbox/purchase-order-snapshots")
    assert response.status_code == 201
    result = response.json()
    assert result["orders"][0]["etag"] == 'W/"header-1"'
    assert result["orders"][0]["lines"][0]["etag"] == 'W/"1"'
    assert result["orders"][0]["lines"][0]["quantity"] == "10.5"
    assert result["orders"][0]["lines"][0]["received_quantity"] == "4.25"
    assert "outstanding_quantity" not in result["orders"][0]["lines"][0]
    with sessions() as db:
        saved = db.scalar(select(BusinessCentralOrderSnapshot))
        assert saved.id == result["snapshot_id"]
        assert saved.tenant_id == TENANT and saved.company_id == COMPANY
        assert saved.environment == "Sandbox"
        assert saved.snapshot["fetched_at"] == result["fetched_at"]
        assert saved.snapshot["orders"][0]["lines"][0]["etag"] == 'W/"1"'
    assert client.get("/api/sandbox/purchase-order-snapshots/latest").json() == result
    monkeypatch.setenv("BC_COMPANY_ID", LINE2)
    assert client.get("/api/sandbox/purchase-order-snapshots/latest").status_code == 404


def test_failed_sync_keeps_existing_snapshot_and_does_not_report_success(snapshot_api, monkeypatch):
    client, sessions = snapshot_api
    fail = False

    def handle(request):
        if "oauth2" in request.url.path:
            return httpx.Response(200, json={"access_token": "reader-token"})
        if request.url.path.endswith("/purchaseOrders"):
            return httpx.Response(200, json={"value": [_order()]})
        if fail:
            return httpx.Response(503)
        return httpx.Response(200, json={"value": [_line()]})

    monkeypatch.setattr(api_app, "BusinessCentralReadClient", lambda config: BusinessCentralReadClient(
        config, transport=httpx.MockTransport(handle)
    ))
    first = client.post("/api/sandbox/purchase-order-snapshots")
    assert first.status_code == 201
    fail = True
    assert client.post("/api/sandbox/purchase-order-snapshots").status_code == 502
    with sessions() as db:
        assert len(db.scalars(select(BusinessCentralOrderSnapshot)).all()) == 1
    assert client.get("/api/sandbox/purchase-order-snapshots/latest").json() == first.json()


def test_sync_persistence_failure_is_reported(snapshot_api, monkeypatch):
    client, sessions = snapshot_api
    monkeypatch.setattr(api_app, "_read_sandbox_open_purchase_orders", lambda config: OpenPurchaseOrders(
        company_id=COMPANY, fetched_at=datetime.now(timezone.utc), orders=[],
    ))

    def fail_insert(*args):
        raise SQLAlchemyError("database unavailable")

    event.listen(BusinessCentralOrderSnapshot, "before_insert", fail_insert)
    try:
        response = client.post("/api/sandbox/purchase-order-snapshots")
    finally:
        event.remove(BusinessCentralOrderSnapshot, "before_insert", fail_insert)
    assert response.status_code == 503
    assert "database unavailable" not in response.text
    with sessions() as db:
        assert db.scalars(select(BusinessCentralOrderSnapshot)).all() == []


def test_empty_success_is_saved(snapshot_api, monkeypatch):
    client, _ = snapshot_api
    monkeypatch.setattr(api_app, "_read_sandbox_open_purchase_orders", lambda config: OpenPurchaseOrders(
        company_id=COMPANY, fetched_at=datetime.now(timezone.utc), orders=[],
    ))
    response = client.post("/api/sandbox/purchase-order-snapshots")
    assert response.status_code == 201
    assert client.get("/api/sandbox/purchase-order-snapshots/latest").json() == response.json()


@pytest.mark.parametrize("method,path", [
    ("post", "/api/sandbox/purchase-order-snapshots"),
    ("get", "/api/sandbox/purchase-order-snapshots/latest"),
])
def test_snapshot_endpoints_require_approver_when_auth_enabled(snapshot_api, monkeypatch, method, path):
    client, _ = snapshot_api
    app.dependency_overrides.pop(auth.require_approval_user)
    app.dependency_overrides[auth.get_current_user] = lambda: auth.CurrentUser("reader")
    monkeypatch.setattr(auth, "settings", SimpleNamespace(auth_enabled=True))
    assert getattr(client, method)(path).status_code == 403
