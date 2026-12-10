"""Private Energy Value chart projections over canonical Finance inputs."""
from copy import copy
from datetime import datetime, timedelta, timezone
from functools import lru_cache

from homeassistant.util import dt as dt_util

from .finance_evidence import gross_flow_evidence, schedule_tariff_pricer
from .measurement_evidence import energy_value, finite_number
from .period_authority import canonical_period_windows

HOUR = timedelta(hours=1)
VALUES = {
    "cost": "grid_cost", "income": "export_revenue",
    "expenditure": "net_grid_energy_expenditure", "gridOnly": "grid_only_consumption_value",
    "solar": "direct_solar_value", "battery": "battery_support_value",
}
CHANNELS = dict(zip(VALUES, ("import", "export", "net_grid_matched", "demand", "solar", "battery"), strict=True))


def hour_bounds(window, now):
    start = window.start.astimezone(timezone.utc)
    rounded = start.replace(minute=0, second=0, microsecond=0)
    return (rounded if start == rounded else rounded + HOUR,
            now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0))


def today_intervals(rows, now):
    """Keep source timestamps in UTC and explicitly expose gaps at civil-day edges."""
    start, end = hour_bounds(canonical_period_windows(now)["today"], now)
    by_stamp = {datetime.fromisoformat(row["at"]): row for row in rows}
    return [by_stamp.get(stamp, {"at": stamp.isoformat()})
            for stamp in (start + index * HOUR for index in range(max(0, (end-start)//HOUR)))]


def finance_rate_resolver(engine, cfg, now):
    """Match the accepted Finance Engine's rate eligibility and date scopes."""
    if not cfg.get("enabled"):
        return None
    mode = str(cfg.get("tariff_mode") or "fixed").lower()
    if mode == "time_of_use" and engine._tou_periods(cfg):
        return schedule_tariff_pricer(cfg, now, legacy_today=True)
    if mode == "fixed" and any(cfg.get(key) for key in (
        "saved_at", "effective_from", "fixed_tariff_history", "tariff_schedule_history"
    )):
        return schedule_tariff_pricer(cfg, now)
    if mode == "dynamic" and (slots := engine._dynamic_slots(cfg)):
        depreciation = finite_number(cfg.get("export_depreciation"))

        def rates(stamp):
            buy = engine._dynamic_rate_for_hour(stamp, slots)
            sell = (buy - depreciation if buy is not None and depreciation is not None and depreciation >= 0
                    and dt_util.as_local(stamp).date() == now.date() else None)
            return buy, sell

        return rates
    return None


def chart_values(totals, expected):
    values = {}
    incomplete = []
    for key, field in VALUES.items():
        covered = totals.get(f"covered_{field}")
        count = totals.get(f"{CHANNELS[key]}_priced_hours" if key != "expenditure" else "net_grid_matched_hours", 0)
        values[key] = covered
        if covered is not None and count < expected:
            incomplete.append(key)
    return {**values, "partial": incomplete}


def priced_chart_hour(row, rates):
    """Presentation projection using Finance's existing qualified meter flows."""
    buy, sell = map(finite_number, rates)
    meter = row.get("gross_meter_evidence") or {}
    (solar, _), (battery, _) = gross_flow_evidence(meter)
    demand = None if meter.get("house_conflicts") else energy_value(meter.get("house_energy_kwh"))

    def amount(value, rate):
        return value * rate if value is not None and rate is not None else None

    cost = amount(energy_value(row.get("grid_import_energy_kwh")), buy)
    income = amount(energy_value(row.get("grid_export_energy_kwh")), sell)
    return {
        "cost": cost, "income": income,
        "expenditure": cost-income if cost is not None and income is not None else None,
        "gridOnly": amount(demand, buy), "solar": amount(solar, buy), "battery": amount(battery, buy),
    }


def sum_hours(hours, expected):
    values, partial = {}, []
    for field in VALUES:
        present = [hour[field] for hour in hours if hour[field] is not None]
        values[field] = round(sum(present), 4) if present else None
        if present and len(present) < expected:
            partial.append(field)
    return {**values, "partial": partial}


def finance_periods(engine, analytics, cfg, now, canonical=None):
    """Reuse canonical cached headlines when current and group verified hourly amounts.

    When a cached headline is not available, aggregate the same priced hours.
    Tests reconcile the fallback and the buckets against the canonical kernel.
    """
    rates = finance_rate_resolver(engine, cfg, now)
    if rates is None:
        return {}
    rates = lru_cache(maxsize=None)(rates)
    detached = copy(engine)
    detached.analytics = analytics
    source_rows, source = detached._finance_hourly_grid_rows()
    windows = canonical_period_windows(now)
    periods = {name: window for name, window in windows.items() if name != "total"}
    bounds = {name: hour_bounds(window, now) for name, window in periods.items()}
    earliest = min(start for start, _ in bounds.values())
    finish = bounds["today"][1]
    indexed = {}
    for row in source_rows:
        stamp = datetime.fromisoformat(row["start"])
        if earliest <= stamp < finish:
            indexed[stamp] = row
    projected = {stamp: priced_chart_hour(row, rates(stamp)) for stamp, row in indexed.items()}
    empties = dict.fromkeys(VALUES)
    result = {}
    for name, (start, end) in bounds.items():
        grouped = {}
        for offset in range(max(0, (end-start)//HOUR)):
            stamp = start + offset * HOUR
            local = dt_util.as_local(stamp)
            key = stamp.isoformat() if name == "today" else local.date().isoformat()[:7 if name == "year" else 10]
            grouped.setdefault(key, []).append(projected.get(stamp, empties))
        series = [{("at" if name == "today" else "date"): key, **sum_hours(hours,len(hours))}
                  for key,hours in grouped.items()]
        expected = max(0, (end-start)//HOUR)
        published = (canonical or {}).get(name)
        summary = (chart_values(published, expected) if published is not None
                   else sum_hours([hour for hours in grouped.values() for hour in hours], expected))
        result[name] = {"rows": series, "summary": summary,
                        "start": periods[name].as_dict()["start"], "completed_through": end.isoformat(),
                        "source": source}
    return result
