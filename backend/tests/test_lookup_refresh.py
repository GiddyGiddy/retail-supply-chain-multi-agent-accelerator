import asyncio
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

import src.app as api_app
import src.external_context.collection as external_context
import test_allocation_validation as allocation_tests
from agents.data_quality.resolvers import Resolution
from src.models import ShipmentManifestLine
from test_allocation_validation import FakeResolver, _lines, _snapshot, _store_snapshot, _submit, _validate

api = allocation_tests.api


class Scripted(FakeResolver):
    """Records every lookup and returns a fixed outcome, or the usual fake one."""

    def __init__(self, outcome: Resolution | None = None) -> None:
        self.outcome, self.keys = outcome, []

    def __call__(self):
        return self

    def resolve(self, provider, key, carrier):
        self.keys.append(key)
        return self.outcome or super().resolve(provider, key, carrier)


def _verified(api):
    client, sessions = api
    _store_snapshot(sessions)
    manifest = _submit(client)
    _validate(client)
    return client, sessions, manifest


def _age(sessions, hours: int) -> None:
    with sessions() as db:
        for line in db.scalars(select(ShipmentManifestLine)):
            line.resolved_at = datetime.now(timezone.utc) - timedelta(hours=hours)
        db.commit()


def _stored(sessions) -> dict:
    with sessions() as db:
        return {line.source_allocation_id: line.resolved_at for line in db.scalars(select(ShipmentManifestLine))}


def test_a_failed_lookup_keeps_the_earlier_result_but_a_definite_answer_replaces_it(api, monkeypatch):
    client, sessions, manifest = _verified(api)
    before, resolved_at = _lines(client, manifest)["ALLOC-001"], _stored(sessions)["ALLOC-001"]

    monkeypatch.setattr(api_app, "ShipmentResolver", Scripted(Resolution("error", "provider_unreachable")))
    assert client.post(f"/api/shipment-manifests/{manifest}/resolve").status_code == 200

    lines = _lines(client, manifest)
    assert lines["ALLOC-001"] == {**before, "resolution_reason": "provider_unreachable"}
    assert _stored(sessions)["ALLOC-001"] == resolved_at
    assert lines["ALLOC-005"]["resolution_status"] == "error"  # it had no result worth keeping

    monkeypatch.setattr(api_app, "ShipmentResolver", Scripted(Resolution("unresolved", "not_found")))
    client.post(f"/api/shipment-manifests/{manifest}/resolve")
    line = _lines(client, manifest)["ALLOC-001"]
    assert (line["resolution_status"], line["shipment_reference"], line["status"]) == ("unresolved", None, "unverified")


def test_only_expiring_open_lookups_are_repeated(api, monkeypatch):
    client, sessions, manifest = _verified(api)
    # A newer snapshot without the parcel's PO closes that line.
    snapshot = _snapshot()
    snapshot["orders"].pop(1)
    _store_snapshot(sessions, snapshot, age=timedelta(0))
    _validate(client)
    resolver = Scripted()
    monkeypatch.setattr(external_context, "SessionLocal", sessions)
    monkeypatch.setattr(external_context, "ShipmentResolver", resolver)

    _age(sessions, hours=11)
    external_context.refresh_manifest_lookups()
    assert resolver.keys == []

    _age(sessions, hours=13)
    external_context.refresh_manifest_lookups()
    # One call for the shared ocean BOL; nothing for the closed parcel line or the unresolved one.
    assert resolver.keys == ["MAEU987654321"]
    assert _lines(client, manifest)["ALLOC-001"]["status"] == "verified"


def test_an_expired_lookup_that_keeps_failing_becomes_unverified(api, monkeypatch):
    client, sessions, manifest = _verified(api)
    resolver = Scripted(Resolution("error", "provider_http_503"))
    monkeypatch.setattr(external_context, "SessionLocal", sessions)
    monkeypatch.setattr(external_context, "ShipmentResolver", resolver)

    _age(sessions, hours=30)
    external_context.refresh_manifest_lookups()

    line = _lines(client, manifest)["ALLOC-001"]
    assert (line["resolution_status"], line["status"]) == ("resolved", "unverified")
    assert line["validation_reasons"] == ["resolution_stale"]


def test_a_failing_lookup_is_retried_once_per_collection_slot(api, monkeypatch):
    _, sessions, _ = _verified(api)
    _age(sessions, hours=13)
    resolver = Scripted(Resolution("error", "provider_unreachable"))

    async def fake_collect(scope, sections=None):
        return {"sources": []}

    monkeypatch.setattr(external_context, "SessionLocal", sessions)
    monkeypatch.setattr(external_context, "ShipmentResolver", resolver)
    monkeypatch.setattr(external_context, "collect", fake_collect)
    slot_time = datetime(2026, 11, 30, 4, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(external_context, "_utcnow", lambda: slot_time)

    asyncio.run(external_context.collect_live({}))
    first = len(resolver.keys)
    asyncio.run(external_context.collect_live({}))
    assert first and len(resolver.keys) == first

    monkeypatch.setattr(external_context, "_utcnow", lambda: slot_time.replace(hour=6))
    asyncio.run(external_context.collect_live({}))
    assert len(resolver.keys) == 2 * first
