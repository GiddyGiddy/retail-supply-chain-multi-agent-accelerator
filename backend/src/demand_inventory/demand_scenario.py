"""Temporary forecast increases from outside evidence, checked and priced by code.

Evidence is severe weather forecasts, search-interest jumps mapped to the item and uploaded
reports tagged with it. An adjustment is kept only if its quote is in the cited evidence, and its
period is limited to what that evidence can support. Overlapping increases do not add up.
"""

import math
import os
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from sqlalchemy.orm import Session

from agents.demand_inventory.demand_scenario import Proposal, propose
from agents.document_reading import plain
from agents.graph.state import SupplyChainState
from src import model_answers
from src.orchestrator.exception_strategy import COLD_C, HOT_C, SEVERE_CONDITIONS, trend_anomalies

LEVELS = {"low": 0.05, "medium": 0.10, "high": 0.20}
TREND_DAYS = 14
REPORT_DAYS = 90


def enabled() -> bool:
    return os.getenv("DEMAND_SCENARIOS_ENABLED", "").strip().lower() == "true"


@dataclass
class Evidence:
    id: str
    kind: str
    text: str
    # The last day an increase based on this evidence may apply.
    until: date


def _day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _range(temperatures: list[float]) -> str:
    low, high = min(temperatures), max(temperatures)
    return str(low) if low == high else f"{low} to {high}"


def weather_evidence(context: dict[str, Any], today: date) -> list[Evidence]:
    """One entry per location and day with severe or extreme weather forecast."""
    days: dict[tuple[str, date], dict[str, Any]] = {}
    for source in context.get("sources", []):
        if source.get("source") != "openweathermap":
            continue
        for item in source.get("observations", []):
            day = _day(item.get("forecast_for"))
            if item.get("status") not in ("available", "freshness_unknown") or day is None or day < today:
                continue
            temperature = item.get("temperature_c")
            severe = SEVERE_CONDITIONS & set(item.get("conditions") or [])
            extreme = isinstance(temperature, (int, float)) and (temperature >= HOT_C or temperature <= COLD_C)
            if severe or extreme:
                entry = days.setdefault((str(item.get("location_id")), day), {"conditions": set(), "temps": []})
                entry["conditions"] |= set(item.get("conditions") or [])
                if isinstance(temperature, (int, float)):
                    entry["temps"].append(temperature)
    return [
        Evidence(
            f"weather:{location}:{day.isoformat()}", "weather",
            f"Weather forecast for {location} on {day.isoformat()}: {', '.join(sorted(entry['conditions']))}"
            + (f", {_range(entry['temps'])} °C" if entry["temps"] else ""),
            day,
        )
        for (location, day), entry in sorted(days.items())
    ]


def evidence_for(context: dict[str, Any], sku: str, today: date) -> list[Evidence]:
    found = weather_evidence(context, today)
    found += [
        Evidence(
            f"trend:{item['keyword']}:{item['geography']}:{str(item['observed_at'])[:10]}", "trend",
            f"Search interest for '{item['keyword']}' in {item['geography']} was {item['value']} on "
            f"{str(item['observed_at'])[:10]}, against an earlier average of {item['earlier_mean']}",
            today + timedelta(days=TREND_DAYS),
        )
        for item in trend_anomalies(context).get(sku, [])
    ]
    for report in context.get("reports", []):
        quotes = [row.get("evidence_quote") for row in report.get("candidates", []) if row.get("evidence_quote")]
        expires = _day(report.get("expires_at"))
        if report.get("status") == "stale" or sku not in report.get("item_numbers", []) or not quotes or not expires:
            continue
        # Only the report's own words: the model's summary of it is not evidence.
        found.append(Evidence(
            f"report:{report['id']}", "report", f"{report.get('source')}: " + " | ".join(quotes),
            min(expires, today + timedelta(days=REPORT_DAYS)),
        ))
    return found


def validate(proposals: Iterable[Proposal], evidence: list[Evidence], today: date) -> list[dict[str, Any]]:
    """Keep proposals that quote their evidence, limited to the days it can support."""
    known = {item.id: item for item in evidence}
    kept = []
    for proposal in proposals:
        item = known.get(proposal.evidence_id)
        start, end = _day(proposal.period_start), _day(proposal.period_end)
        if item is None or start is None or end is None or plain(proposal.quote) not in plain(item.text):
            continue
        start, end = max(start, today), min(end, item.until)
        if start <= end:
            kept.append({
                "type": f"{item.kind}_surge", "level": proposal.level, "percent": round(LEVELS[proposal.level] * 100),
                "from": start.isoformat(), "to": end.isoformat(), "evidence_id": item.id,
                "evidence": item.text, "quote": proposal.quote, "rationale": proposal.rationale,
            })
    return kept


def daily_increase(adjustments: list[dict[str, Any]], day: date) -> float:
    """The largest increase that covers the day, as a fraction."""
    return max((
        LEVELS[row["level"]] for row in adjustments
        if date.fromisoformat(row["from"]) <= day <= date.fromisoformat(row["to"])
    ), default=0.0)


def extra_units(adjustments: list[dict[str, Any]], weekly_demand: int, lead_days: int, today: date) -> int:
    """Additional forecast demand within the lead time, rounded up."""
    daily = round(weekly_demand / 7, 2)
    extra = sum(daily * daily_increase(adjustments, today + timedelta(days=n)) for n in range(lead_days))
    return math.ceil(round(extra, 6))


def combine(
    proposal: SupplyChainState, variants: dict[str, SupplyChainState], adjustments: list[dict[str, Any]], extra: int,
) -> SupplyChainState:
    """Keep the proposal as it is and put the quantities with the increase beside it for a person."""
    def quantity(state: SupplyChainState) -> int:
        return state["reorder_quantity"] if state.get("requires_human_approval") else 0

    check = proposal.get("demand_check")
    base = {"standard": check["standard_quantity"] if check else quantity(proposal)}
    if check:
        base["adjusted"] = check["adjusted_quantity"]
    changed = {
        choice: state for choice, state in variants.items()
        if state.get("status") != "needs_human_review" and quantity(state) not in (0, base[choice])
    }
    record: dict[str, Any] = {
        "adjustments": adjustments, "extra_units": extra,
        "quantities": {choice: quantity(state) for choice, state in changed.items()},
    }
    note = f"Outside evidence suggests {extra} more units of demand in the lead time."
    if changed:
        record["variants"] = changed
        record["signature"] = model_answers.key(
            "scenario", {choice: quantity(state) - base[choice] for choice, state in changed.items()},
        )
    if not proposal.get("requires_human_approval") and "standard" in changed:
        record["only_scenario"] = True
        standard = changed["standard"]
        return {
            **standard, **({"demand_check": check} if check else {}), "scenario": record,
            "summary": f"Nothing is needed on the sales forecast. {note} {standard['summary']}",
        }
    return {**proposal, "scenario": record, "summary": f"{proposal['summary']} {note}"}


def adjustments_for(
    db: Session, sku: str, *, description: str | None, weekly_demand: int, context: dict[str, Any],
    lessons: list[dict[str, Any]], today: date,
) -> list[dict[str, Any]]:
    """Checked increases for one item; empty without forecast demand or evidence."""
    evidence = evidence_for(context, sku, today)
    if weekly_demand <= 0 or not evidence:
        return []
    # Asked once per set of evidence; the date is left out so it is not asked again every day.
    key = model_answers.key("scenario", sku, weekly_demand, [(item.id, item.text) for item in evidence])
    saved = model_answers.saved(db, key)
    if saved is None:
        proposals = propose({
            "item": sku, "description": description, "weekly_forecast": weekly_demand,
            "today": today.isoformat(),
            "evidence": [{"id": item.id, "kind": item.kind, "text": item.text} for item in evidence],
            "policy_lessons": lessons,
        })
        if proposals is None:
            return []
        saved = {"adjustments": [proposal.model_dump() for proposal in proposals]}
        model_answers.save(db, key, saved)
    return validate([Proposal.model_validate(row) for row in saved["adjustments"]], evidence, today)
