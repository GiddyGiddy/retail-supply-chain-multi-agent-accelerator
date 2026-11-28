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
from src.database import SessionLocal
from src.models import ExternalContextReport, ExternalContextRun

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
    run = db.scalar(select(ExternalContextRun).order_by(ExternalContextRun.day.desc()).limit(1))
    if run is None:
        return {
            "status": "unavailable",
            "reason": "No external context collection has completed",
            "sources": [],
            "reports": reports,
        }
    if run.status != "complete" or run.snapshot is None:
        return {
            "status": "unavailable",
            "reason": f"Collection for {run.day} is {run.status}; check operator logs",
            "sources": [],
            "reports": reports,
        }
    snapshot = dict(run.snapshot)
    sources = []
    for source in snapshot.get("sources", []):
        source = dict(source)
        if source.get("source") == "project44":
            source = {key: source[key] for key in ("source", "status", "reason", "observations") if key in source}
            if not isinstance(source.get("observations"), list):
                source["status"] = "unavailable"
                source["reason"] = "Invalid shipment observations; no PO impact can be established"
                source["observations"] = []
        observations = []
        seen: dict[tuple, Any] = {}
        conflict = False
        for item in source.get("observations", []):
            if source.get("source") == "project44" and not isinstance(item, dict):
                source["status"] = "unavailable"
                source["reason"] = "Invalid shipment observation; no PO impact can be established"
                observations = []
                break
            item = dict(item)
            if source.get("source") == "project44" or item.get("kind") == "shipment_event":
                try:
                    if source.get("source") != "project44":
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
    snapshot["collection_day"] = run.day
    snapshot["advisory_only"] = True
    snapshot["mapping_warning"] = f"{MAPPING_UNAVAILABLE}; no affected PO is established."
    snapshot["reports"] = reports
    return snapshot


async def collect_today(scope: dict[str, Any]) -> None:
    day = _utcnow().date().isoformat()
    with SessionLocal() as db:
        db.add(ExternalContextRun(day=day, status="started"))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return
        try:
            snapshot = await collect(scope)
        except Exception:
            logger.exception("External context collection failed; no automatic retry for this day")
            run = db.get(ExternalContextRun, day)
            if run is not None:
                run.status = "failed"
                run.finished_at = _utcnow()
                db.commit()
            return
        run = db.get(ExternalContextRun, day)
        if run is not None:
            run.snapshot = snapshot
            run.status = "complete"
            run.finished_at = _utcnow()
            db.commit()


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
        await collect_today(scope)
        await asyncio.sleep(600)
