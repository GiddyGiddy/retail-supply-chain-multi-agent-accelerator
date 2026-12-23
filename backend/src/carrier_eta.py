"""Keep the extension's carrier ETA table in Business Central in step with current tracking.

Only that table is written. A purchase order changes only when a planner accepts a date in
Business Central. Rows are removed when tracking no longer supports them, and they expire on
their own if this application stops updating them.
"""

import asyncio
import logging
import os
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from agents.external_context.shipment_providers import SHIPMENT_PROVIDERS, aware_time
from agents.tools.business_central import API_HOST, BusinessCentralClient, BusinessCentralConfig, BusinessCentralError
from src.allocation_validation import latest_snapshot, max_age
from src.delay_impact import inbound_buffer_days, shipment_etas
from src.external_context import get_latest
from src.integrations.business_central_reader import OpenPurchaseOrders
from src.manifests import ManifestScope, current_manifests, manifest_scope_from_env
from src.sandbox_target import SandboxVerifierCredentials, verify_sandbox_target

logger = logging.getLogger(__name__)
info_logger = logging.getLogger("uvicorn.error")

START_SECONDS = 90
INTERVAL_SECONDS = 600
MAX_PAGES = 20
# Expiry moves with every collection; smaller differences are not worth a write.
EXPIRY_TOLERANCE = timedelta(minutes=5)
Rows = dict[tuple[str, int], dict[str, Any]]


def carrier_eta_enabled() -> bool:
    return os.getenv("BC_CARRIER_ETA_ENABLED", "").strip().lower() == "true"


def _expiries(context: dict[str, Any]) -> dict[tuple[str, str], datetime]:
    """How long each shipment's current observation stays valid."""
    found: dict[tuple[str, str], datetime] = {}
    for source in context.get("sources", []):
        if source.get("source") not in SHIPMENT_PROVIDERS:
            continue
        for item in source.get("observations", []):
            expiry = aware_time(item.get("expires_at"))
            if item.get("status") != "available" or expiry is None:
                continue
            key = (item["shipment_provider"], item["shipment_reference"])
            found[key] = max(expiry, found.get(key, expiry))
    return found


def desired_rows(
    db: Session, scope: ManifestScope, context: dict[str, Any], *, now: datetime | None = None,
) -> Rows | None:
    """One row per tracked purchase line, or None when the data is too old to say anything."""
    now = now or datetime.now(timezone.utc)
    saved = latest_snapshot(db, scope)
    if saved is None:
        return None
    fetched = saved.fetched_at if saved.fetched_at.tzinfo else saved.fetched_at.replace(tzinfo=timezone.utc)
    if now - fetched > max_age():
        return None
    try:
        snapshot = OpenPurchaseOrders.model_validate(saved.snapshot)
    except ValidationError:
        return None
    lines = {str(line.id): (order.number, line) for order in snapshot.orders for line in order.lines}
    etas, expiries = shipment_etas(context), _expiries(context)
    rows: Rows = {}
    for manifest, _ in current_manifests(db, scope):
        if manifest.status != "active":
            continue
        for claim in manifest.lines:
            key = (claim.tracker_provider, claim.shipment_reference)
            if (
                claim.status != "verified" or claim.bc_snapshot_id != saved.id
                or claim.bc_purchase_order_line_id not in lines or key not in etas or key not in expiries
            ):
                continue
            number, line = lines[claim.bc_purchase_order_line_id]
            if line.sequence is None or line.received_quantity >= line.quantity:
                continue
            buffer = inbound_buffer_days() if claim.tracker_provider == "terminal49" else 0
            receipt = max(etas[key] + timedelta(days=buffer), now.date())
            current = rows.get((number, line.sequence))
            # A line split over several shipments is complete only when the last one arrives.
            if current is None or receipt.isoformat() > current["proposedReceiptDate"]:
                rows[number, line.sequence] = {
                    "documentNumber": number, "lineNumber": line.sequence,
                    "carrierEta": etas[key].isoformat(), "proposedReceiptDate": receipt.isoformat(),
                    "provider": claim.tracker_provider, "shipmentReference": claim.shipment_reference,
                    "expiresAt": expiries[key].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
    return rows


def _differs(existing: dict[str, Any], wanted: dict[str, Any]) -> bool:
    if any(existing.get(name) != wanted[name] for name in (
        "carrierEta", "proposedReceiptDate", "provider", "shipmentReference",
    )):
        return True
    old, new = aware_time(existing.get("expiresAt")), aware_time(wanted["expiresAt"])
    return old is None or abs(new - old) > EXPIRY_TOLERANCE


class CarrierEtaClient(BusinessCentralClient):
    """The purchasing identity, limited in Business Central to the extension's carrier ETA table."""

    @property
    def _url(self) -> str:
        return (
            f"{API_HOST}/v2.0/{self.config.tenant_id}/{self.config.environment}"
            f"/api/inventarmind/logistics/v1.0/companies({self.config.company_id})/carrierEtas"
        )

    def _call(
        self, method: str, url: str, *, json: dict[str, Any] | None = None, etag: str | None = None,
    ) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self._access_token()}", "Accept": "application/json"}
        if etag:
            headers["If-Match"] = etag
        response = self._http.request(method, url, json=json, headers=headers)
        if response.status_code >= 400:
            raise BusinessCentralError(f"Carrier ETA {method} failed with HTTP {response.status_code}")
        return response.json() if response.content else {}

    def existing(self) -> list[dict[str, Any]]:
        url, rows = self._url, []
        for _ in range(MAX_PAGES):
            body = self._call("GET", url)
            rows.extend(body.get("value", []))
            url = body.get("@odata.nextLink")
            if not url:
                return rows
            if urlsplit(url).netloc != urlsplit(API_HOST).netloc:
                raise BusinessCentralError("Business Central returned an unsafe pagination link")
        raise BusinessCentralError("Too many carrier ETA rows")

    def sync(self, wanted: Rows) -> dict[str, int]:
        counts = {"created": 0, "updated": 0, "deleted": 0, "failed": 0}
        current = {(row["documentNumber"], row["lineNumber"]): row for row in self.existing()}

        def write(outcome: str, method: str, url: str, **kwargs: Any) -> None:
            try:
                self._call(method, url, **kwargs)
                counts[outcome] += 1
            except (BusinessCentralError, httpx.HTTPError):
                logger.exception("Could not write a carrier ETA row")
                counts["failed"] += 1

        for key, row in current.items():
            address = f"{self._url}({row['id']})"
            if key not in wanted:
                write("deleted", "DELETE", address, etag=row["@odata.etag"])
            elif _differs(row, wanted[key]):
                changes = {k: v for k, v in wanted[key].items() if k not in ("documentNumber", "lineNumber")}
                write("updated", "PATCH", address, json=changes, etag=row["@odata.etag"])
        for key, row in wanted.items():
            if key not in current:
                write("created", "POST", self._url, json=row)
        return counts


def push(session_factory: Callable[[], Session]) -> dict[str, int] | None:
    config = BusinessCentralConfig.from_env()
    config.validate()
    verify_sandbox_target(config, SandboxVerifierCredentials.from_env())
    scope = manifest_scope_from_env()
    with session_factory() as db:
        # One replica at a time, or both would create the same row.
        if db.get_bind().dialect.name == "postgresql" and not db.scalar(
            select(func.pg_try_advisory_xact_lock(func.hashtext("bc-carrier-eta")))
        ):
            return None
        wanted = desired_rows(db, scope, get_latest(db))
        if wanted is None:
            return None
        client = CarrierEtaClient(config)
        try:
            counts = client.sync(wanted)
        finally:
            client.close()
    if any(counts.values()):
        info_logger.info("Carrier ETAs in Business Central: %s", ", ".join(f"{v} {k}" for k, v in counts.items() if v))
    return counts


async def carrier_eta_loop(session_factory: Callable[[], Session]) -> None:
    if not carrier_eta_enabled():
        return
    await asyncio.sleep(START_SECONDS)
    while True:
        try:
            await asyncio.to_thread(push, session_factory)
        except Exception:
            logger.exception("Could not update carrier ETAs in Business Central")
        await asyncio.sleep(INTERVAL_SECONDS)
