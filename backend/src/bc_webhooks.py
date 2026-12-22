"""Business Central change notifications, used only as a signal to re-read Business Central.

A notification carries no quantities that are trusted: it is verified, published to the event
topic, and the consumer then runs the normal sync and replenishment evaluation. The 6-hour
schedule stays as the safety net for anything missed.
"""

import asyncio
import json
import logging
import os
import re
import secrets
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from aiokafka import AIOKafkaConsumer
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from agents.tools.business_central import API_HOST, BusinessCentralConfig
from src.event_bus import event_bus
from src.integrations.business_central_reader import (
    BusinessCentralReadClient, BusinessCentralReadConfig, BusinessCentralReadError,
)
from src.kafka_config import kafka_client_config
from src.sandbox_target import SandboxVerifierCredentials, verify_sandbox_target

logger = logging.getLogger(__name__)
# Uvicorn only configures its own loggers, so informational lines go through this one.
info_logger = logging.getLogger("uvicorn.error")

TOPIC = "inventory-events"
CONSUMER_GROUP = "inventarmind-replenishment-trigger"
EVENT_TYPE = "bc_change"
# Posting a receipt or shipment creates item ledger entries; editing a card only touches the item.
RESOURCES = ("items", "itemLedgerEntries", "salesOrders", "purchaseOrders")
MAX_NOTIFICATIONS = 1000
# Business Central already delays and groups notifications, so only a short wait is added.
DEBOUNCE_SECONDS = 5
RETRY_SECONDS = 30
SUBSCRIPTION_START_SECONDS = 60
SUBSCRIPTION_CHECK_SECONDS = 600
# Business Central drops a subscription after three days unless it is renewed.
RENEW_BEFORE = timedelta(hours=24)

_RESOURCE_PATTERN = re.compile(r"companies\(([0-9a-fA-F-]{36})\)/([A-Za-z]+)")


class WebhookRejected(ValueError):
    """The notification is not one this application asked for."""


def webhooks_enabled() -> bool:
    return os.getenv("BC_WEBHOOKS_ENABLED", "").strip().lower() == "true"


def client_state() -> str:
    return os.getenv("BC_WEBHOOK_CLIENT_STATE", "").strip()


def notification_url() -> str:
    return os.getenv("BC_WEBHOOK_URL", "").strip()


def change_event(body: bytes, expected_state: str) -> dict[str, Any] | None:
    """Verify a notification payload and reduce it to an event, or None if nothing is relevant."""
    try:
        payload = json.loads(body)
    except ValueError as error:
        raise WebhookRejected("Invalid notification") from error
    rows = payload.get("value") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or len(rows) > MAX_NOTIFICATIONS:
        raise WebhookRejected("Invalid notification")
    company = os.getenv("BC_COMPANY_ID", "").strip().lower()
    changes = set()
    for row in rows:
        state = row.get("clientState") if isinstance(row, dict) else None
        if not isinstance(state, str) or not secrets.compare_digest(state.encode(), expected_state.encode()):
            raise WebhookRejected("Unknown client state")
        match = _RESOURCE_PATTERN.search(str(row.get("resource")))
        if match and match.group(1).lower() == company and match.group(2) in RESOURCES:
            changes.add((match.group(2), str(row.get("changeType"))[:20]))
    if not changes:
        return None
    return {
        "type": EVENT_TYPE,
        "changes": [{"entity": entity, "change_type": change} for entity, change in sorted(changes)],
        "received_at": datetime.now(timezone.utc).isoformat(),
    }


class SubscriptionClient(BusinessCentralReadClient):
    """Uses the read identity: a subscription is a delivery setting, not business data."""

    def ensure_subscriptions(self, url: str, state: str, *, now: datetime | None = None) -> list[str]:
        """Create missing and renew expiring subscriptions. Returns what was changed."""
        now = now or datetime.now(timezone.utc)
        token = self._access_token()
        root = f"{API_HOST}/v2.0/{self.config.tenant_id}/{self.config.environment}/api/v2.0"
        existing = self._pages(
            "subscriptions", token, base=root,
            fields="subscriptionId,notificationUrl,resource,expirationDateTime",
        )
        mine = {}
        for row in existing:
            # Matched on company and entity, so a differently written resource is not subscribed twice.
            match = _RESOURCE_PATTERN.search(str(row.get("resource")))
            if match and row.get("notificationUrl") == url:
                mine[match.group(1).lower(), match.group(2).lower()] = row
        changed, failed = [], []
        for name in RESOURCES:
            resource = f"/api/v2.0/companies({self.config.company_id})/{name}"
            body = {"notificationUrl": url, "resource": resource, "clientState": state}
            headers = {"Authorization": f"Bearer {token}"}
            current = mine.get((self.config.company_id.lower(), name.lower()))
            try:
                if current is None:
                    response = self._http.post(f"{root}/subscriptions", headers=headers, json=body)
                elif datetime.fromisoformat(current["expirationDateTime"].replace("Z", "+00:00")) - now < RENEW_BEFORE:
                    response = self._http.patch(
                        f"{root}/subscriptions('{current['subscriptionId']}')",
                        headers={**headers, "If-Match": current["@odata.etag"]}, json=body,
                    )
                else:
                    continue
                response.raise_for_status()
                changed.append(name)
            except httpx.HTTPStatusError as error:
                failed.append(f"{name}: HTTP {error.response.status_code} {error.response.text[:300]}")
            except (httpx.HTTPError, KeyError, ValueError, AttributeError) as error:
                failed.append(f"{name}: {type(error).__name__}")
        if failed:
            # The response text comes from Business Central and never contains our credentials.
            raise BusinessCentralReadError("Webhook subscriptions failed. " + "; ".join(failed))
        return changed


def ensure_subscriptions(session_factory: Callable[[], Session]) -> None:
    url, state = notification_url(), client_state()
    if not url.startswith("https://") or not state:
        logger.warning("Set BC_WEBHOOK_URL (https) and BC_WEBHOOK_CLIENT_STATE to subscribe to Business Central")
        return
    config = BusinessCentralReadConfig.from_env()
    config.validate()
    verify_sandbox_target(
        BusinessCentralConfig(
            tenant_id=config.tenant_id, client_id=config.client_id, client_secret=config.client_secret,
            company_id=config.company_id, environment=config.environment,
        ),
        SandboxVerifierCredentials.from_env(),
    )
    with session_factory() as db:
        # Replicas would otherwise create the same subscription at the same time.
        if db.get_bind().dialect.name == "postgresql" and not db.scalar(
            select(func.pg_try_advisory_xact_lock(func.hashtext("bc-webhook-subscriptions")))
        ):
            return
        with SubscriptionClient(config) as client:
            changed = client.ensure_subscriptions(url, state)
    if changed:
        info_logger.info("Business Central webhook subscriptions created or renewed: %s", ", ".join(changed))


async def subscription_loop(session_factory: Callable[[], Session]) -> None:
    if not webhooks_enabled():
        return
    # Business Central calls the URL back while subscribing, so the app must be serving first.
    await asyncio.sleep(SUBSCRIPTION_START_SECONDS)
    while True:
        try:
            await event_bus.start()
            if event_bus.connected:
                await asyncio.to_thread(ensure_subscriptions, session_factory)
        except Exception:
            logger.exception("Could not maintain Business Central webhook subscriptions")
        await asyncio.sleep(SUBSCRIPTION_CHECK_SECONDS)


def _is_change(value: bytes) -> bool:
    try:
        return json.loads(value).get("type") == EVENT_TYPE
    except (ValueError, AttributeError):
        return False


async def _listen(changed: asyncio.Event) -> None:
    while True:
        consumer = None
        try:
            consumer = AIOKafkaConsumer(
                TOPIC, **kafka_client_config(), group_id=CONSUMER_GROUP, auto_offset_reset="earliest",
            )
            await consumer.start()
            async for message in consumer:
                if _is_change(message.value):
                    changed.set()
        except Exception:
            logger.exception("Business Central change consumer failed; retrying")
        finally:
            if consumer is not None:
                with suppress(Exception):
                    await consumer.stop()
        await asyncio.sleep(RETRY_SECONDS)


async def evaluate_on_change(changed: asyncio.Event, run_once: Callable[[], bool]) -> None:
    """Collect a burst of changes into one run. run_once returns False if it has to be tried again."""
    while True:
        await changed.wait()
        await asyncio.sleep(DEBOUNCE_SECONDS)
        # Cleared before the run, so a change arriving during it causes another one.
        changed.clear()
        try:
            if not await asyncio.to_thread(run_once):
                changed.set()
        except Exception:
            logger.exception("Change-triggered replenishment failed")


async def trigger_loop(run_once: Callable[[], bool]) -> None:
    if not webhooks_enabled():
        return
    changed = asyncio.Event()
    await asyncio.gather(_listen(changed), evaluate_on_change(changed, run_once))
