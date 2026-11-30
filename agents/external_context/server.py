"""MCP tools for read-only external context. Run with stdio transport."""

import logging
import os
import re
from datetime import datetime, timedelta, timezone

import httpx
from mcp.server.fastmcp import FastMCP

from agents.external_context.adapters import fetch_shipment
from agents.external_context.http_settings import tls_verify

mcp = FastMCP("inventarmind-external-context")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _unavailable(source: str, reason: str) -> dict:
    return {"source": source, "status": "unavailable", "reason": reason, "observations": []}


@mcp.tool()
async def weather(latitude: float, longitude: float, location_id: str) -> dict:
    """Fetch a five-day weather forecast for a configured location."""
    key = os.getenv("OPENWEATHER_API_KEY", "")
    if not key:
        return _unavailable("openweathermap", "Provider credentials are not configured")
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180) or not location_id:
        return _unavailable("openweathermap", "Invalid configured location")
    fetched = _now()
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=False, verify=tls_verify()) as client:
            response = await client.get(
                "https://api.openweathermap.org/data/2.5/forecast",
                params={"lat": latitude, "lon": longitude, "appid": key, "units": "metric"},
            )
            response.raise_for_status()
            payload = response.json()
        entries = payload["list"]
        if not isinstance(entries, list) or not entries:
            raise ValueError("Missing forecast")
        observations = []
        for entry in entries:
            valid_at = datetime.fromtimestamp(entry["dt"], timezone.utc)
            observations.append({
                "source": "openweathermap",
                "kind": "weather_forecast",
                "location_id": location_id,
                "observed_at": None,
                "fetched_at": fetched.isoformat(),
                "forecast_for": valid_at.isoformat(),
                "expires_at": min(fetched + timedelta(hours=6), valid_at + timedelta(hours=3)).isoformat(),
                "confidence": None,
                "temperature_c": entry["main"]["temp"],
                "conditions": [item["main"] for item in entry["weather"]],
            })
        return {"source": "openweathermap", "status": "available", "observations": observations}
    except (httpx.HTTPError, ValueError, KeyError, TypeError, OverflowError, ImportError):
        return _unavailable("openweathermap", "Forecast request failed or returned invalid data")


@mcp.tool()
async def trends(keywords: list[str], geography: str, max_charge_usd: float) -> dict:
    """Run the configured Apify Trends actor with a hard per-run charge cap."""
    token = os.getenv("APIFY_API_TOKEN", "")
    if not token:
        return _unavailable("apify_trends", "Provider credentials are not configured")
    if (
        not keywords or len(keywords) > 20
        or any(not isinstance(word, str) or not word.strip() or len(word) > 100 for word in keywords)
        or not re.fullmatch(r"[A-Z]{2}(?:-[A-Z0-9]{1,3})?", geography)
        or not 0 < max_charge_usd <= 2
    ):
        return _unavailable("apify_trends", "Invalid configured keywords, geography, or charge cap")
    fetched = _now()
    try:
        async with httpx.AsyncClient(timeout=310, follow_redirects=False, verify=tls_verify()) as client:
            response = await client.post(
                "https://api.apify.com/v2/actors/sondalabs~google-trends-scraper/run-sync-get-dataset-items",
                headers={"Authorization": f"Bearer {token}"},
                params={"maxTotalChargeUsd": max_charge_usd, "timeout": 300},
                json={
                    "keywords": keywords, "geo": geography, "dataTypes": ["interest_over_time"],
                    "timeframe": "today 12-m", "dailyHistory": True, "maxRows": 3000,
                    "skipEmptyRows": False,
                },
            )
            response.raise_for_status()
            rows = response.json()
        if not isinstance(rows, list):
            raise ValueError("Invalid dataset")
        summaries = [row for row in rows if isinstance(row, dict) and row.get("type") == "run_summary"]
        if len(summaries) != 1:
            return _unavailable("apify_trends", "Actor run summary is missing; results may be incomplete")
        summary = summaries[0]
        if any(
            isinstance(summary.get(field), bool) or not isinstance(summary.get(field), int)
            for field in ("queries", "queriesOk", "queriesFailed", "lost429", "rows")
        ):
            return _unavailable("apify_trends", "Actor run summary is invalid; results may be incomplete")
        if summary.get("queriesFailed", 0) or summary.get("lost429", 0):
            return _unavailable("apify_trends", "Actor reported failed or rate-limited queries")
        if summary["queriesOk"] != summary["queries"]:
            return _unavailable("apify_trends", "Actor did not complete every query")
        if summary.get("rows", 0) >= 3000:
            return _unavailable("apify_trends", "Actor reached the row cap; results may be incomplete")
        observations = []
        for row in rows:
            if not isinstance(row, dict) or row.get("type") != "interest_over_time":
                continue
            value = row.get("value")
            if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100):
                raise ValueError("Invalid trend value")
            if row.get("keyword") not in keywords or row.get("geo") != geography:
                raise ValueError("Unexpected trend scope")
            datetime.fromisoformat(row["date"])
            observations.append({
                "source": "apify_trends",
                "kind": "search_interest",
                "keyword": row["keyword"],
                "geography": geography,
                "observed_at": row.get("date"),
                "fetched_at": fetched.isoformat(),
                "forecast_for": None,
                "expires_at": (fetched + timedelta(days=2)).isoformat(),
                "confidence": None,
                "value": value,
                "granularity": row.get("granularity"),
                "date_end": row.get("dateEnd"),
                "comparison_group": row.get("comparisonGroup"),
                "rescaled": row.get("isRescaled"),
                "partial": row.get("isPartial"),
                "source_url": row.get("sourceUrl"),
            })
        if not observations:
            return _unavailable("apify_trends", "No trend observations were returned")
        return {"source": "apify_trends", "status": "available", "observations": observations}
    except (httpx.HTTPError, ValueError, KeyError, TypeError, ImportError):
        return _unavailable("apify_trends", "Actor request failed or returned invalid data; run outcome may be unknown")


@mcp.tool()
async def shipment(provider: str, reference: str) -> dict:
    """Read one existing shipment's tracking from Terminal49, AfterShip or DHL, without changing it."""
    return await fetch_shipment(provider, reference)


if __name__ == "__main__":
    mcp.run(transport="stdio")
