"""Provider-neutral shipment identity and timestamp helpers (no network access).

A shipment reference is the provider's own stable identifier, never a free-form
number that could resolve to a different shipment:

* terminal49 - the Terminal49 shipment ID (UUID)
* aftership  - the AfterShip tracking ID (32 hex characters)
* dhl        - the DHL tracking number (the adapter verifies the response echoes it)
"""

import re
from datetime import datetime
from typing import Any
from uuid import UUID

SHIPMENT_PROVIDERS = ("terminal49", "aftership", "dhl")
_AFTERSHIP_ID = re.compile(r"[0-9a-f]{32}")
_DHL_NUMBER = re.compile(r"[A-Za-z0-9-]{5,40}")
_LABEL = re.compile(r"[A-Za-z0-9_.-]{1,60}")


def normalize_reference(provider: str, reference: Any) -> str:
    """Return the canonical reference or raise ValueError."""
    if provider not in SHIPMENT_PROVIDERS or not isinstance(reference, str):
        raise ValueError("Invalid shipment provider or reference")
    value = reference.strip()
    if provider == "terminal49":
        return str(UUID(value))
    if provider == "aftership":
        value = value.lower()
        if not _AFTERSHIP_ID.fullmatch(value):
            raise ValueError("Invalid AfterShip tracking ID")
        return value
    if not _DHL_NUMBER.fullmatch(value):
        raise ValueError("Invalid DHL tracking number")
    return value


def aware_time(value: Any) -> datetime | None:
    """Parse a provider timestamp. Timestamps without an offset are not guessed."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else None


def delay(planned: datetime | None, estimate: datetime | None) -> tuple[float | None, str]:
    if planned is None or estimate is None:
        return None, "unavailable"
    hours = (estimate - planned).total_seconds() / 3600
    if abs(hours) > 365 * 24:
        return None, "out_of_range"
    return round(max(hours, 0), 2), "delayed" if hours > 0 else "not_delayed"


def safe_label(value: Any) -> str | None:
    """Keep short provider codes; drop free text, which is untrusted."""
    return value if isinstance(value, str) and _LABEL.fullmatch(value) else None
