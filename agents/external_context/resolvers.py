"""Resolve manifest shipment keys to a tracking provider's own shipment reference.

Read-only lookups. A key resolves only when exactly one provider shipment matches the
number, the carrier and (for ocean) the container. Anything else is an explicit,
coded non-resolution. No carrier mapping is ever guessed.
"""

import json
import os
import re
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from agents.external_context.http_settings import tls_verify
from agents.external_context.shipment_providers import normalize_reference

TERMINAL49_SHIPMENTS = "https://api.terminal49.com/v2/shipments"
AFTERSHIP_TRACKINGS = "https://api.aftership.com/tracking/2026-07/trackings"
Status = Literal["resolved", "unresolved", "ambiguous", "error"]


@dataclass(frozen=True)
class Resolution:
    status: Status
    reason: str
    reference: str | None = None
    containers: tuple[str, ...] = ()


def _norm(value: Any) -> str:
    return re.sub(r"\s+", "", value).upper() if isinstance(value, str) else ""


def carrier_slugs() -> dict[str, str]:
    """Explicit carrier-code to AfterShip-slug mapping from SHIPMENT_CARRIER_SLUGS (JSON object)."""
    try:
        raw = json.loads(os.getenv("SHIPMENT_CARRIER_SLUGS", "") or "{}")
    except ValueError:
        return {}
    if not isinstance(raw, dict):
        return {}
    return {_norm(key): value.strip().lower() for key, value in raw.items()
            if isinstance(key, str) and isinstance(value, str) and re.fullmatch(r"[a-z0-9-]{1,60}", value.strip().lower())}


class ShipmentResolver:
    def __init__(self, *, transport: httpx.BaseTransport | None = None) -> None:
        self._http = httpx.Client(transport=transport, timeout=15.0, follow_redirects=False, verify=tls_verify())

    def __enter__(self) -> "ShipmentResolver":
        return self

    def __exit__(self, *args: object) -> None:
        self._http.close()

    def resolve(self, provider: str, key: str, carrier_code: str) -> Resolution:
        try:
            if provider == "terminal49":
                return self._terminal49(key, carrier_code)
            if provider == "aftership":
                return self._aftership(key, carrier_code)
            if provider == "dhl":
                # DHL numbers are their own reference; the tracking adapter checks the response identity.
                return Resolution("resolved", "provider_identity", normalize_reference("dhl", key))
        except ValueError:
            return Resolution("error", "invalid_reference")
        return Resolution("error", "unsupported_provider")

    def _get(self, url: str, headers: dict[str, str], params: dict[str, str]) -> Any | Resolution:
        try:
            response = self._http.get(url, headers=headers, params=params)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as error:
            return Resolution("error", f"provider_http_{error.response.status_code}")
        except httpx.HTTPError:
            return Resolution("error", "provider_unreachable")
        except ValueError:
            return Resolution("error", "invalid_response")

    def aftership_slugs(self, tracking_number: str) -> set[str]:
        """Which carriers AfterShip already tracks this number under; empty if unknown. Read-only."""
        key = os.getenv("AFTERSHIP_API_KEY", "")
        if not key:
            return set()
        body = self._get(
            AFTERSHIP_TRACKINGS, {"as-api-key": key}, {"tracking_numbers": tracking_number, "limit": "10"},
        )
        try:
            return {
                str(item["slug"]).lower() for item in body["data"]["trackings"]
                if _norm(item["tracking_number"]) == _norm(tracking_number)
            }
        except (KeyError, TypeError, AttributeError):
            return set()

    def _terminal49(self, bol: str, scac: str) -> Resolution:
        key = os.getenv("TERMINAL49_API_KEY", "")
        if not key:
            return Resolution("error", "credentials_missing")
        body = self._get(
            TERMINAL49_SHIPMENTS,
            {"Authorization": f"Token {key}", "Accept": "application/vnd.api+json"},
            {"filter[number]": bol, "include": "containers", "page[size]": "10"},
        )
        if isinstance(body, Resolution):
            return body
        try:
            shipments = [
                item for item in body["data"]
                if item["type"] == "shipment" and bol_matches(item["attributes"], bol)
            ]
            if not shipments:
                return Resolution("unresolved", "not_found")
            if len(shipments) > 1:
                return Resolution("ambiguous", "multiple_matches")
            shipment = shipments[0]
            if _norm(shipment["attributes"].get("shipping_line_scac")) != _norm(scac):
                return Resolution("unresolved", "carrier_mismatch")
            shipment_id = shipment["id"]
            containers = tuple(
                _norm(item["attributes"]["number"]) for item in body.get("included", [])
                if item.get("type") == "container"
            )
            return Resolution("resolved", "exact_match", normalize_reference("terminal49", shipment_id), containers)
        except (KeyError, TypeError, ValueError, AttributeError):
            return Resolution("error", "invalid_response")

    def _aftership(self, tracking_number: str, carrier_code: str) -> Resolution:
        key = os.getenv("AFTERSHIP_API_KEY", "")
        if not key:
            return Resolution("error", "credentials_missing")
        slug = carrier_slugs().get(_norm(carrier_code))
        if slug is None:
            return Resolution("unresolved", "carrier_unmapped")
        body = self._get(
            AFTERSHIP_TRACKINGS, {"as-api-key": key}, {"tracking_numbers": tracking_number, "limit": "10"},
        )
        if isinstance(body, Resolution):
            return body
        try:
            same_number = [
                item for item in body["data"]["trackings"] if _norm(item["tracking_number"]) == _norm(tracking_number)
            ]
            matches = [item for item in same_number if str(item["slug"]).lower() == slug]
            if not matches:
                return Resolution("unresolved", "carrier_mismatch" if same_number else "not_found")
            if len(matches) > 1:
                return Resolution("ambiguous", "multiple_matches")
            return Resolution("resolved", "exact_match", normalize_reference("aftership", str(matches[0]["id"])))
        except (KeyError, TypeError, ValueError, AttributeError):
            return Resolution("error", "invalid_response")


def bol_matches(attributes: dict[str, Any], bol: str) -> bool:
    return _norm(bol) in {_norm(attributes.get("bill_of_lading_number")), _norm(attributes.get("normalized_number"))}


norm_key = _norm
