"""Baseline demand forecast from posted sales, by SKU, location and week. Code only.

Weekly sales are smoothed with the same exponential smoothing demand_inventory uses. Weeks far
above the usual level are capped first, so a one-off bulk sale does not raise the forecast for
every later week. Safety stock and open sales orders are never part of the forecast.
"""

import math
import os
from dataclasses import dataclass
from datetime import date, timedelta
from statistics import median
from typing import Any

from agents.graph.nodes.demand_inventory import forecast_daily_demand
from src.integrations.business_central_reader import DemandSnapshot

MIN_WEEKS = 4
# A week above this multiple of the usual week is treated as a one-off.
CAP_MULTIPLE = 3


@dataclass
class Forecast:
    weekly: float
    weeks: int
    capped_weeks: int
    # Median of the weeks with sales: what a week with any demand usually looks like.
    usual_week: float = 0.0


def enabled() -> bool:
    return os.getenv("DEMAND_FORECAST_ENABLED", "").strip().lower() == "true"


def weekly_series(demand: DemandSnapshot, sku: str, today: date, location: str | None = None) -> list[float]:
    """Net sales per complete week since the first sale; None for location adds all locations."""
    if demand.history_start is None:
        return []
    totals: dict[date, float] = {}
    for row in demand.weekly_sales:
        if row.item_number == sku and (location is None or row.location_code == location):
            totals[row.week_start] = totals.get(row.week_start, 0.0) + float(row.quantity)
    if not totals:
        return []
    this_week = today - timedelta(days=today.weekday())
    week, series = max(min(totals), demand.history_start), []
    while week < this_week:
        series.append(max(totals.get(week, 0.0), 0.0))
        week += timedelta(weeks=1)
    return series


def smooth(series: list[float]) -> Forecast | None:
    if len(series) < MIN_WEEKS:
        return None
    selling = [value for value in series if value > 0]
    cap = CAP_MULTIPLE * median(selling) if len(selling) >= MIN_WEEKS else math.inf
    level = forecast_daily_demand([min(value, cap) for value in series])
    return Forecast(
        round(level, 2), len(series), sum(value > cap for value in series), median(selling) if selling else 0.0,
    )


def item_forecast(demand: DemandSnapshot, sku: str, today: date, location: str | None = None) -> Forecast | None:
    return smooth(weekly_series(demand, sku, today, location))


def baseline_forecast(
    demand: DemandSnapshot, sku: str, today: date, weeks: int,
) -> dict[tuple[str, str, date], float]:
    """(sku, location, period start) to forecast quantity for the coming weeks."""
    locations = sorted({row.location_code for row in demand.weekly_sales if row.item_number == sku})
    found = {}
    for location in locations:
        forecast = item_forecast(demand, sku, today, location)
        if forecast:
            for index in range(weeks):
                found[sku, location, today + timedelta(weeks=index)] = forecast.weekly
    return found


def weekly_demand(
    demand: DemandSnapshot | None, sku: str, planned: int, today: date,
) -> tuple[int, dict[str, Any] | None]:
    """Weekly demand to plan with: the planner's own figure if set, else the history forecast."""
    if planned or demand is None or not enabled():
        return planned, None
    forecast = item_forecast(demand, sku, today)
    if forecast is None:
        return planned, None
    by_location = {
        location: item.weekly
        for location in sorted({row.location_code for row in demand.weekly_sales if row.item_number == sku})
        if location and (item := item_forecast(demand, sku, today, location))
    }
    # Rounded up, so a fraction never hides a shortage.
    return math.ceil(forecast.weekly), {
        "source": "sales_history", "weekly": forecast.weekly, "weeks": forecast.weeks,
        "capped_weeks": forecast.capped_weeks, "usual_week": forecast.usual_week, "by_location": by_location,
    }
