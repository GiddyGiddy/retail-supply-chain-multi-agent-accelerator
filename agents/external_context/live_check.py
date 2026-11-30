"""Operator-run check of the real MCP tools against live providers.

Each run calls one provider through the same stdio MCP client as the scheduler and
prints only a sanitized structural summary: no credentials, no raw provider payloads.

    python -m agents.external_context.live_check weather --lat 52.52 --lon 13.405 --location-id LOC
    python -m agents.external_context.live_check shipment --provider terminal49 --reference <shipment UUID>
    python -m agents.external_context.live_check shipment --provider aftership --reference <tracking id>
    python -m agents.external_context.live_check shipment --provider dhl --reference <tracking number>
    python -m agents.external_context.live_check trends --keyword grill --geo DE --confirm-paid-run
"""

import argparse
import asyncio
import json
import re
import sys
from collections import Counter
from datetime import datetime
from typing import Any

from agents.external_context.client import collect
from agents.external_context.shipment_providers import SHIPMENT_PROVIDERS

_SAFE_LABEL = re.compile(r"[A-Za-z0-9_]{1,40}")
_TIME_FIELDS = ("observed_at", "forecast_for", "expires_at")


def _label(value: Any) -> str:
    return value if isinstance(value, str) and _SAFE_LABEL.fullmatch(value) else "<other>"


def _parse(value: Any) -> datetime | None:
    """Parse an ISO timestamp or date; a result without tzinfo has no timezone."""
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def summarize_source(source: dict[str, Any]) -> dict[str, Any]:
    observations = [item for item in source.get("observations", []) if isinstance(item, dict)]
    fields: dict[str, Counter] = {}
    for item in observations:
        for key, value in item.items():
            fields.setdefault(key, Counter())[type(value).__name__] += 1
    parsed = {name: [_parse(item.get(name)) for item in observations] for name in _TIME_FIELDS}
    summary: dict[str, Any] = {
        "source": _label(source.get("source")),
        "status": _label(source.get("status")),
        "reason": source.get("reason") if isinstance(source.get("reason"), str) and len(source["reason"]) <= 200 else None,
        "observation_count": len(observations),
        "kinds": dict(Counter(_label(item.get("kind")) for item in observations)),
        "field_types": {key: dict(counts) for key, counts in sorted(fields.items())},
        "missing_timestamps": {name: sum(1 for value in values if value is None) for name, values in parsed.items()},
        "timestamps_without_timezone": {
            name: sum(1 for value in values if value is not None and value.utcoffset() is None)
            for name, values in parsed.items()
        },
    }
    for name, values in parsed.items():
        times = [value for value in values if value is not None and value.utcoffset() is not None]
        if times:
            summary[f"{name}_range"] = [min(times).isoformat(), max(times).isoformat()]
        dates = [value for value in values if value is not None and value.utcoffset() is None]
        if dates:
            summary[f"{name}_dates_without_timezone_range"] = [min(dates).isoformat(), max(dates).isoformat()]
    if any(item.get("kind") == "shipment_event" for item in observations):
        summary["event_types"] = dict(Counter(_label(item.get("event_type")) for item in observations))
        summary["delay_statuses"] = dict(Counter(_label(item.get("delay_status")) for item in observations))
        summary["mapping_statuses"] = dict(Counter(_label(item.get("mapping_status")) for item in observations))
    if any(item.get("kind") == "search_interest" for item in observations):
        values = [item["value"] for item in observations if isinstance(item.get("value"), (int, float))]
        summary["null_values"] = sum(1 for item in observations if item.get("value") is None)
        if values:
            summary["value_range"] = [min(values), max(values)]
        summary["keywords"] = len({item.get("keyword") for item in observations})
        summary["partial_periods"] = sum(1 for item in observations if item.get("partial") is True)
    return summary


def build_scope(args: argparse.Namespace) -> dict[str, Any]:
    if args.provider == "weather":
        return {"weather": [{"latitude": args.lat, "longitude": args.lon, "location_id": args.location_id}]}
    if args.provider == "shipment":
        return {"shipments": [{"provider": args.provider_name, "reference": args.reference}]}
    if not args.confirm_paid_run:
        raise SystemExit("Refusing to start a paid Apify run without --confirm-paid-run (cap: USD 2).")
    return {"trends": {
        "geography": args.geo,
        "mappings": [{"keyword": word, "sku": "LIVE-CHECK", "location_id": "LIVE-CHECK"} for word in args.keyword],
    }}


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = root.add_subparsers(dest="provider", required=True)
    weather = sub.add_parser("weather")
    weather.add_argument("--lat", type=float, required=True)
    weather.add_argument("--lon", type=float, required=True)
    weather.add_argument("--location-id", required=True)
    shipment = sub.add_parser("shipment")
    shipment.add_argument("--provider", dest="provider_name", choices=SHIPMENT_PROVIDERS, required=True)
    shipment.add_argument("--reference", required=True)
    trends = sub.add_parser("trends")
    trends.add_argument("--keyword", action="append", required=True)
    trends.add_argument("--geo", required=True)
    trends.add_argument("--confirm-paid-run", action="store_true")
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    expected = args.provider_name if args.provider == "shipment" else {
        "weather": "openweathermap", "trends": "apify_trends",
    }[args.provider]
    result = asyncio.run(collect(build_scope(args)))
    # collect() labels a failed tool call by tool name rather than provider source name.
    sources = [
        summarize_source(source) for source in result["sources"] if source.get("source") in {expected, args.provider}
    ]
    print(json.dumps({"provider": args.provider, "sources": sources}, indent=2, sort_keys=True))
    return 0 if sources and all(source["status"] == "available" for source in sources) else 1


if __name__ == "__main__":
    sys.exit(main())
