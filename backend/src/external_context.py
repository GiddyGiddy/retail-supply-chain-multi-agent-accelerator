"""Scheduled, advisory-only context collection and durable run status."""

import asyncio
import logging
import os
from datetime import datetime, timezone
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from agents.external_context.client import collect
from agents.external_context.scope import parse_scope
from agents.external_context.shipment_mapping import (
    MAPPING_UNAVAILABLE,
    unmatched_shipment_observation,
)
from agents.external_context.shipment_providers import SHIPMENT_PROVIDERS
from src.database import SessionLocal
from src.models import ExternalContextLiveRun, ExternalContextReport, ExternalContextRun

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def get_latest(db: Session) -> dict[str, Any]:
    now = _utcnow()
    reports = []
    for report in db.scalars(
        select(ExternalContextReport).order_by(ExternalContextReport.created_at.desc()).limit(20)
    ):
        expiry = report.expires_at
        if expiry.utcoffset() is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        reports.append({
            "id": report.id, "source": report.source,
            "observed_at": report.observed_at.isoformat(),
            "fetched_at": report.created_at.isoformat(),
            "forecast_for": None, "confidence": None,
            "expires_at": expiry.isoformat(),
            "status": "stale" if expiry <= now else "unverified",
            **report.result,
        })
    daily = db.scalar(select(ExternalContextRun).order_by(ExternalContextRun.day.desc()).limit(1))
    live = db.scalar(select(ExternalContextLiveRun).order_by(ExternalContextLiveRun.slot.desc()).limit(1))
    if daily is None and live is None:
        return {
            "status": "unavailable",
            "reason": "No external context collection has completed",
            "sources": [],
            "reports": reports,
        }
    raw_sources: list[Any] = []
    for run, label, identity in (
        (daily, "trends", daily.day if daily else None), (live, "live", live.slot if live else None),
    ):
        if run is None:
            continue
        if run.status != "complete" or not isinstance(run.snapshot, dict):
            raw_sources.append({
                "source": f"{label}_collection", "status": "unavailable",
                "reason": f"Collection {identity} is {run.status}; check operator logs", "observations": [],
            })
            continue
        raw_sources.extend(run.snapshot.get("sources", []))
    snapshot: dict[str, Any] = {}
    sources = []
    for source in raw_sources:
        source = dict(source)
        if source.get("source") in SHIPMENT_PROVIDERS:
            source = {key: source[key] for key in ("source", "status", "reason", "observations") if key in source}
            if not isinstance(source.get("observations"), list):
                source["status"] = "unavailable"
                source["reason"] = "Invalid shipment observations; no PO impact can be established"
                source["observations"] = []
        observations = []
        seen: dict[tuple, Any] = {}
        conflict = False
        for item in source.get("observations", []):
            if source.get("source") in SHIPMENT_PROVIDERS and not isinstance(item, dict):
                source["status"] = "unavailable"
                source["reason"] = "Invalid shipment observation; no PO impact can be established"
                observations = []
                break
            item = dict(item)
            if source.get("source") in SHIPMENT_PROVIDERS or item.get("kind") == "shipment_event":
                try:
                    if source.get("source") not in SHIPMENT_PROVIDERS:
                        raise ValueError("Unexpected shipment source")
                    item = unmatched_shipment_observation(item)
                except ValueError:
                    source["status"] = "unavailable"
                    source["reason"] = "Invalid shipment observation; no PO impact can be established"
                    observations = []
                    break
            try:
                expiry = datetime.fromisoformat(item["expires_at"])
                item["status"] = (
                    "stale" if expiry <= now else
                    "freshness_unknown" if not item.get("observed_at") else
                    "unavailable" if item.get("kind") == "search_interest" and item.get("value") is None else
                    "available"
                )
            except (KeyError, ValueError, TypeError):
                item["status"] = "unavailable"
            if item.get("kind") == "search_interest":
                key = (item.get("keyword"), item.get("geography"), item.get("observed_at"),
                       item.get("comparison_group"))
                if key in seen and seen[key] != item.get("value"):
                    conflict = True
                seen[key] = item.get("value")
            observations.append(item)
        source["observations"] = observations
        if conflict:
            source["status"] = "conflicting"
            source["reason"] = "Conflicting trend values for the same scope and time"
        elif source.get("status") == "available" and observations and all(
            item["status"] == "stale" for item in observations
        ):
            source["status"] = "stale"
        elif source.get("status") == "available" and any(
            item["status"] != "available" for item in observations
        ):
            source["status"] = "degraded"
            source["reason"] = "Some observations are stale, missing, or have unknown source freshness"
        sources.append(source)
    snapshot["sources"] = sources
    statuses = {source.get("status") for source in sources}
    snapshot["status"] = "available" if statuses == {"available"} else "degraded"
    snapshot["collection_day"] = daily.day if daily else None
    snapshot["live_collection_slot"] = live.slot if live else None
    snapshot["advisory_only"] = True
    snapshot["mapping_warning"] = f"{MAPPING_UNAVAILABLE}; no affected PO is established."
    snapshot["reports"] = reports
    return snapshot


def _live_interval_hours() -> int:
    try:
        value = int(os.getenv("EXTERNAL_CONTEXT_LIVE_INTERVAL_HOURS", "3"))
    except ValueError:
        return 3
    return value if 1 <= value <= 24 else 3


def _live_slot(now: datetime) -> str:
    interval = _live_interval_hours()
    return f"{now.date().isoformat()}T{now.hour // interval * interval:02d}"


async def _collect_once(
    model: Any, key_field: str, key: str, scope: dict[str, Any], sections: tuple[str, ...],
) -> None:
    """Reserve the slot before calling providers so a restart cannot repeat the attempt."""
    with SessionLocal() as db:
        db.add(model(**{key_field: key}, status="started"))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return
        try:
            snapshot = await collect(scope, sections=sections)
        except Exception:
            logger.exception("External context collection failed; no automatic retry for this period")
            run = db.get(model, key)
            if run is not None:
                run.status = "failed"
                run.finished_at = _utcnow()
                db.commit()
            return
        run = db.get(model, key)
        if run is not None:
            run.snapshot = snapshot
            run.status = "complete"
            run.finished_at = _utcnow()
            db.commit()


async def collect_today(scope: dict[str, Any]) -> None:
    """Daily run for the paid trends source."""
    await _collect_once(ExternalContextRun, "day", _utcnow().date().isoformat(), scope, ("trends",))


async def collect_live(scope: dict[str, Any]) -> None:
    """Frequent run for weather and shipment tracking, which expire within hours."""
    await _collect_once(ExternalContextLiveRun, "slot", _live_slot(_utcnow()), scope, ("weather", "shipments"))


async def scheduler() -> None:
    if os.getenv("EXTERNAL_CONTEXT_ENABLED", "").lower() != "true":
        return
    raw_scope = os.getenv("EXTERNAL_CONTEXT_SCOPE", "")
    try:
        scope = parse_scope(raw_scope)
    except (ValueError, ValidationError):
        logger.error("External context enabled but scope is not configured or invalid; collection disabled")
        return
    while True:
        await collect_live(scope)
        await collect_today(scope)
        await asyncio.sleep(600)
