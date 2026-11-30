"""Use the local MCP server through its stdio transport."""

import os
import sys
import json
from datetime import timedelta
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import TextContent

from agents.external_context.shipment_mapping import unmatched_shipment_observation


_PROVIDER_KEYS = (
    "OPENWEATHER_API_KEY", "APIFY_API_TOKEN", "TERMINAL49_API_KEY", "AFTERSHIP_API_KEY", "DHL_API_KEY",
)
# Needed for outbound HTTPS behind corporate proxies and TLS inspection.
_NETWORK_SETTINGS = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR",
    "EXTERNAL_CONTEXT_SYSTEM_CA_STORE",
)


def server_environment() -> dict[str, str]:
    """Environment passed to the MCP server subprocess: an allowlist, not the full environment."""
    names = ("PATH", "SYSTEMROOT", "WINDIR", "PYTHONPATH", *_PROVIDER_KEYS, *_NETWORK_SETTINGS)
    return {key: os.environ[key] for key in names if key in os.environ}


ALL_SECTIONS = ("weather", "trends", "shipments")


async def collect(scope: dict[str, Any], sections: tuple[str, ...] = ALL_SECTIONS) -> dict[str, Any]:
    """Collect only the requested scope sections; others are neither called nor reported."""
    wanted = set(sections)
    environment = server_environment()
    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "agents.external_context.server"],
        env=environment,
    )
    results: list[dict[str, Any]] = []
    async with stdio_client(server) as (read, write):
        async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=320)) as session:
            await session.initialize()
            calls: list[tuple[str, dict[str, Any]]] = []
            if "weather" in wanted:
                calls.extend(("weather", location) for location in scope.get("weather", []))
                if not scope.get("weather"):
                    results.append({"source": "openweathermap", "status": "unavailable",
                                    "reason": "No location mapping configured", "observations": []})
            trends_config = scope.get("trends")
            if "trends" in wanted and trends_config:
                calls.append(("trends", {
                    "keywords": list(dict.fromkeys(item["keyword"] for item in trends_config["mappings"])),
                    "geography": trends_config["geography"],
                    "max_charge_usd": 2.0,
                }))
            elif "trends" in wanted:
                results.append({"source": "apify_trends", "status": "unavailable",
                                "reason": "No keyword and SKU/location mapping configured", "observations": []})
            if "shipments" in wanted:
                calls.extend(("shipment", dict(item)) for item in scope.get("shipments", []))
                if not scope.get("shipments"):
                    results.append({"source": "shipment_tracking", "status": "unavailable",
                                    "reason": "No shipment references configured", "observations": []})
            for name, arguments in calls:
                result = await session.call_tool(name, arguments)
                try:
                    if result.isError:
                        raise ValueError("Tool reported an error")
                    data = result.structuredContent
                    if data is None and len(result.content) == 1 and isinstance(result.content[0], TextContent):
                        data = json.loads(result.content[0].text)
                    if (
                        not isinstance(data, dict)
                        or not isinstance(data.get("source"), str)
                        or data.get("status") not in {"available", "unavailable"}
                        or not isinstance(data.get("observations"), list)
                        or any(not isinstance(item, dict) for item in data["observations"])
                    ):
                        raise ValueError("Invalid MCP result")
                    expected_source = (
                        arguments["provider"] if name == "shipment"
                        else {"weather": "openweathermap", "trends": "apify_trends"}[name]
                    )
                    if data["source"] != expected_source:
                        raise ValueError("MCP result has an unexpected source")
                    if name != "shipment" and any(
                        item.get("kind") == "shipment_event" for item in data["observations"]
                    ):
                        raise ValueError("Shipment observation came from an unexpected source")
                    if name == "shipment":
                        data["observations"] = [
                            unmatched_shipment_observation(
                                item, expected_provider=arguments["provider"],
                                expected_reference=arguments["reference"],
                            )
                            for item in data["observations"]
                        ]
                        data = {key: data[key] for key in ("source", "status", "reason", "observations") if key in data}
                except (ValueError, TypeError, KeyError):
                    results.append({
                        "source": arguments["provider"] if name == "shipment" else name,
                        "status": "unavailable",
                        "reason": "MCP tool failed or returned invalid data", "observations": [],
                    })
                    continue
                if name == "trends":
                    mappings = trends_config["mappings"]
                    for observation in data.get("observations", []):
                        observation["affected"] = [
                            {"sku": item["sku"], "location_id": item["location_id"]}
                            for item in mappings if item["keyword"] == observation.get("keyword")
                        ]
                results.append(data)
    return {"sources": results}
