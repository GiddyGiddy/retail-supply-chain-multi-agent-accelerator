import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

import src.app as api_app
import src.bc_webhooks as webhooks
import test_allocation_validation as allocation_tests
from src.integrations.business_central_reader import BusinessCentralReadConfig, BusinessCentralReadError
from src.models import ReplenishmentRun
from src.demand_inventory.replenishment import ReplenishmentReport, run_scheduled, run_triggered
from test_business_central_reader import CLIENT, COMPANY, TENANT

api = allocation_tests.api
STATE = "a-long-random-client-state"
URL = "https://app.example.com/api/bc-webhooks"


@pytest.fixture
def published(monkeypatch):
    events = []

    async def publish(topic, event):
        events.append((topic, event))
        return True

    monkeypatch.setenv("BC_WEBHOOKS_ENABLED", "true")
    monkeypatch.setenv("BC_WEBHOOK_CLIENT_STATE", STATE)
    monkeypatch.setenv("BC_COMPANY_ID", COMPANY)
    monkeypatch.setattr(api_app.event_bus, "publish", publish)
    return events


def _notification(entity="items", state=STATE, company=COMPANY, change="updated"):
    return {
        "subscriptionId": "s1", "clientState": state, "changeType": change,
        "resource": f"api/v2.0/companies({company})/{entity}(26814998-936a-401c-81c1-0e848a64971d)",
    }


def test_handshake_and_verified_changes_are_published(api, published):
    client, _ = api
    handshake = client.post("/api/bc-webhooks", params={"validationToken": "abc123"})
    assert (handshake.status_code, handshake.text) == (200, "abc123")

    response = client.post("/api/bc-webhooks", json={"value": [
        _notification(), _notification(), _notification("itemLedgerEntries", change="created"),
        _notification("customers"), _notification(company="11111111-1111-1111-1111-111111111111"),
    ]})

    assert response.status_code == 200
    [(topic, event)] = published
    assert topic == "inventory-events"
    assert event["changes"] == [
        {"entity": "itemLedgerEntries", "change_type": "created"}, {"entity": "items", "change_type": "updated"},
    ]
    assert STATE not in json.dumps(event)


def test_unverified_or_undeliverable_notifications_are_refused(api, published, monkeypatch):
    client, _ = api
    forged = {"value": [_notification(), _notification(state="guess")]}
    assert client.post("/api/bc-webhooks", json=forged).status_code == 401
    assert client.post("/api/bc-webhooks", content=b"not json").status_code == 401
    assert published == []

    async def unavailable(topic, event):
        return False

    # 503 makes Business Central retry instead of deleting the subscription.
    monkeypatch.setattr(api_app.event_bus, "publish", unavailable)
    assert client.post("/api/bc-webhooks", json={"value": [_notification()]}).status_code == 503

    monkeypatch.setenv("BC_WEBHOOKS_ENABLED", "false")
    assert client.post("/api/bc-webhooks", params={"validationToken": "abc"}).status_code == 404


def test_changes_during_a_run_and_refused_slots_are_not_lost(monkeypatch):
    monkeypatch.setattr(webhooks, "DEBOUNCE_SECONDS", 0.01)

    async def scenario():
        changed, runs = asyncio.Event(), []
        loop = asyncio.get_running_loop()

        def run_once():
            runs.append(len(runs))
            if len(runs) == 1:
                return False  # the slot was taken
            if len(runs) == 2:
                loop.call_soon_threadsafe(changed.set)  # a change arrives during the run
            return True

        worker = asyncio.create_task(webhooks.evaluate_on_change(changed, run_once))
        for _ in range(3):
            changed.set()  # a burst becomes one attempt
        await asyncio.sleep(0.3)
        worker.cancel()
        return len(runs)

    assert asyncio.run(scenario()) == 3


def test_triggered_runs_are_limited_per_window_and_reported_apart(api):
    client, sessions = api
    now = datetime(2026, 12, 1, 6, 7, tzinfo=timezone.utc)

    def report(db):
        return ReplenishmentReport(status="ok", generated_at=now)

    run_scheduled(sessions, report, now=now - timedelta(hours=1))
    assert run_triggered(sessions, report, now=now) is True
    assert run_triggered(sessions, report, now=now + timedelta(seconds=30)) is False
    assert run_triggered(sessions, report, now=now + timedelta(minutes=1)) is True

    with sessions() as db:
        assert sorted(db.scalars(select(ReplenishmentRun.slot))) == [
            "2026-12-01T00", "2026-12-01T06:07", "2026-12-01T06:08",
        ]
    assert client.get("/api/replenishment/status").json()["last_run"]["trigger"] == "bc_change"


def test_subscriptions_are_created_renewed_and_left_alone():
    now = datetime.now(timezone.utc)
    base = f"/api/v2.0/companies({COMPANY})"
    existing = [
        {"subscriptionId": "fresh", "notificationUrl": URL, "resource": f"{base}/items",
         "expirationDateTime": (now + timedelta(days=2)).isoformat(), "@odata.etag": "e1"},
        {"subscriptionId": "old", "notificationUrl": URL, "resource": f"{base[1:]}/salesOrders",
         "expirationDateTime": (now + timedelta(hours=2)).isoformat(), "@odata.etag": "e2"},
        {"subscriptionId": "other", "notificationUrl": "https://elsewhere.example.com", "resource": f"{base}/purchaseOrders",
         "expirationDateTime": (now + timedelta(days=2)).isoformat(), "@odata.etag": "e3"},
    ]
    writes = []

    def handle(request):
        if "oauth2" in request.url.path:
            return httpx.Response(200, json={"access_token": "t"})
        if request.method == "GET":
            return httpx.Response(200, json={"value": existing})
        writes.append((request.method, request.url.path.rsplit("/", 1)[-1], request.headers.get("If-Match"),
                       json.loads(request.content)["resource"].rsplit("/", 1)[-1]))
        if json.loads(request.content)["resource"].endswith("/purchaseOrders"):
            return httpx.Response(403, json={"error": {"message": "no permission"}})
        return httpx.Response(201, json={})

    config = BusinessCentralReadConfig(
        tenant_id=TENANT, environment="Sandbox", company_id=COMPANY, client_id=CLIENT, client_secret="x", enabled=True,
    )
    with webhooks.SubscriptionClient(config, transport=httpx.MockTransport(handle)) as client:
        # One refused resource is reported but does not stop the others.
        with pytest.raises(BusinessCentralReadError, match="purchaseOrders: HTTP 403"):
            client.ensure_subscriptions(URL, STATE, now=now)

    assert writes == [
        ("POST", "subscriptions", None, "itemLedgerEntries"),
        ("PATCH", "subscriptions('old')", "e2", "salesOrders"),
        ("POST", "subscriptions", None, "purchaseOrders"),
    ]
