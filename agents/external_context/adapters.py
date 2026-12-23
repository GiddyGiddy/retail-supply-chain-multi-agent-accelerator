"""Read-only shipment tracking adapters. Each returns the same normalized result shape.

Adapters never create or modify provider records. Credentials come from the
environment; base URLs are fixed constants, and redirects are not followed.
"""

import os
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from agents.external_context.http_settings import tls_verify
from agents.external_context.shipment_mapping import MAPPING_UNAVAILABLE
from agents.external_context.shipment_providers import (
    SHIPMENT_PROVIDERS, aware_time, delay, normalize_reference, safe_label,
)

TERMINAL49_URL = "https://api.terminal49.com/v2/shipments/{reference}"
AFTERSHIP_URL = "https://api.aftership.com/tracking/2026-07/trackings/{reference}"
DHL_URL = "https://api-eu.dhl.com/track/shipments"
FRESHNESS = timedelta(hours=6)


_STATUS_HINTS = {
    401: "credentials were rejected",
    403: "access denied; the key or plan may not allow reads",
    404: "no shipment found for this reference",
    429: "rate limited",
}


def _status_reason(code: int) -> str:
    hint = _STATUS_HINTS.get(code, "server error" if code >= 500 else "request rejected")
    return f"Shipment request failed (HTTP {code}): {hint}"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def unavailable(source: str, reason: str) -> dict[str, Any]:
    return {"source": source, "status": "unavailable", "reason": reason, "observations": []}


def _observation(
    provider: str, reference: str, fetched: datetime, *, event_type: str | None,
    observed_at: datetime | None, forecast_for: datetime | None = None,
    planned_at: datetime | None = None, actual_at: datetime | None = None,
) -> dict[str, Any]:
    hours, status = delay(planned_at, forecast_for or actual_at)
    expiry = fetched + FRESHNESS
    if observed_at is not None:
        expiry = min(expiry, observed_at + FRESHNESS)
    return {
        "source": provider, "kind": "shipment_event",
        "shipment_provider": provider, "shipment_reference": reference,
        "event_id": None, "event_type": event_type,
        "observed_at": observed_at.isoformat() if observed_at else None,
        "fetched_at": fetched.isoformat(),
        "forecast_for": forecast_for.isoformat() if forecast_for else None,
        "planned_at": planned_at.isoformat() if planned_at else None,
        "actual_at": actual_at.isoformat() if actual_at else None,
        "delay_hours": hours, "delay_status": status,
        "expires_at": expiry.isoformat(), "confidence": None,
        "mapping_status": "unmatched", "mapping_reason": MAPPING_UNAVAILABLE,
    }


def _terminal49(reference: str, payload: Any, fetched: datetime) -> list[dict[str, Any]] | str:
    data = payload["data"]
    if data["type"] != "shipment" or str(data["id"]).lower() != reference:
        raise ValueError("Shipment identity mismatch")
    attrs = data["attributes"]
    if attrs.get("line_tracking_stopped_at"):
        return "Terminal49 stopped tracking this shipment"
    observed = aware_time(attrs.get("line_tracking_last_succeeded_at"))
    original = aware_time(attrs.get("pod_original_eta_at"))
    observations = []
    arrived = attrs.get("pod_ata_at") is not None
    for event_type, field, planned in (
        ("POD_ETA", "pod_eta_at", original), ("DESTINATION_ETA", "destination_eta_at", None),
    ):
        raw = attrs.get(field)
        # Once the vessel has arrived, the port ETA is history and the arrival supersedes it.
        if raw is None or (arrived and event_type == "POD_ETA"):
            continue
        estimate = aware_time(raw)
        if estimate is None:
            raise ValueError("Shipment timestamp lacks a timezone")
        observations.append(_observation(
            "terminal49", reference, fetched, event_type=event_type,
            observed_at=observed, forecast_for=estimate, planned_at=planned,
        ))
    if attrs.get("pod_ata_at") is not None:
        arrived = aware_time(attrs["pod_ata_at"])
        if arrived is None:
            raise ValueError("Shipment timestamp lacks a timezone")
        observations.append(_observation(
            "terminal49", reference, fetched, event_type="POD_ARRIVED",
            observed_at=observed, planned_at=original, actual_at=arrived,
        ))
    return observations or "Terminal49 returned no ETA or arrival milestones"


def _aftership(reference: str, payload: Any, fetched: datetime) -> list[dict[str, Any]] | str:
    if payload["meta"]["code"] != 200:
        raise ValueError("Unexpected AfterShip response")
    data = payload["data"]
    if str(data["id"]).lower() != reference:
        raise ValueError("Shipment identity mismatch")
    latest = (data.get("latest_estimated_delivery") or {}).get("datetime")
    first = (data.get("first_estimated_delivery") or {}).get("datetime")
    # Date-only or offset-free estimates cannot be placed on the UTC timeline.
    estimate, planned = aware_time(latest), aware_time(first)
    delivered = data.get("tag") == "Delivered"
    return [_observation(
        "aftership", reference, fetched, event_type=safe_label(data.get("tag")),
        observed_at=aware_time(data.get("updated_at")), forecast_for=estimate, planned_at=planned,
        actual_at=aware_time(data.get("shipment_delivery_date")) if delivered else None,
    )]


def _dhl_time(value: Any) -> datetime | None:
    """DHL omits the offset for times local to the event. Only the calendar date is used from these."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else parsed.replace(tzinfo=timezone.utc)


def _dhl(reference: str, payload: Any, fetched: datetime) -> list[dict[str, Any]] | str:
    shipments = payload["shipments"]
    if not isinstance(shipments, list) or len(shipments) != 1:
        return "DHL did not return exactly one shipment for this tracking number"
    shipment = shipments[0]
    if str(shipment["id"]) != reference:
        return "DHL resolved this number to a different shipment, piece or reference"
    status = shipment.get("status") or {}
    code = safe_label(status.get("statusCode"))
    delivered = code == "delivered"
    estimate = shipment.get("estimatedTimeOfDelivery") or (
        shipment.get("estimatedDeliveryTimeFrame") or {}
    ).get("estimatedThrough")
    return [_observation(
        "dhl", reference, fetched, event_type=code,
        # DHL answers with the current state, so an old last scan does not make the answer stale.
        observed_at=fetched,
        forecast_for=None if delivered else _dhl_time(estimate),
        actual_at=_dhl_time(status.get("timestamp")) if delivered else None,
    )]


_PARSERS = {"terminal49": _terminal49, "aftership": _aftership, "dhl": _dhl}


def _request(provider: str, reference: str) -> tuple[str, dict[str, str], dict[str, str]] | None:
    if provider == "terminal49":
        key = os.getenv("TERMINAL49_API_KEY", "")
        return (TERMINAL49_URL.format(reference=reference),
                {"Authorization": f"Token {key}", "Accept": "application/vnd.api+json"}, {}) if key else None
    if provider == "aftership":
        key = os.getenv("AFTERSHIP_API_KEY", "")
        return (AFTERSHIP_URL.format(reference=reference), {"as-api-key": key}, {}) if key else None
    key = os.getenv("DHL_API_KEY", "")
    return (DHL_URL, {"DHL-API-Key": key, "Accept": "application/json"}, {"trackingNumber": reference}) if key else None


async def fetch_shipment(provider: str, reference: str) -> dict[str, Any]:
    if provider not in SHIPMENT_PROVIDERS:
        return unavailable("shipment_tracking", "Unsupported shipment provider")
    try:
        reference = normalize_reference(provider, reference)
    except ValueError:
        return unavailable(provider, "Invalid shipment reference")
    request = _request(provider, reference)
    if request is None:
        return unavailable(provider, "Provider credentials are not configured")
    url, headers, params = request
    fetched = _now()
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=False, verify=tls_verify()) as client:
            response = await client.get(url, headers=headers, params=params)
            response.raise_for_status()
            payload = response.json()
        result = _PARSERS[provider](reference, payload, fetched)
    except httpx.HTTPStatusError as error:
        return unavailable(provider, _status_reason(error.response.status_code))
    except ImportError:
        return unavailable(provider, "EXTERNAL_CONTEXT_SYSTEM_CA_STORE is set but the truststore package is not installed")
    except httpx.HTTPError as error:
        return unavailable(
            provider, f"Shipment request failed: network error ({type(error).__name__}); check proxy, TLS inspection and firewall",
        )
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return unavailable(provider, "Shipment response was not in the expected format")
    if isinstance(result, str):
        return unavailable(provider, result)
    return {"source": provider, "status": "available", "observations": result}
