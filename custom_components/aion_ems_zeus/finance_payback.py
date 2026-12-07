"""Qualified days and a separately labeled no-storage payback scenario."""
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from math import isfinite

from homeassistant.util import dt as dt_util

from .period_authority import canonical_period_start

REQUIRED_DAYS = 365


def summarize_days(priced, now, *, practical=None):
    """Count complete local days with aligned data, including both DST folds."""
    grouped = defaultdict(list)
    for stamp, row in priced.items():
        grouped[dt_util.as_local(stamp).date()].append(row)
    result = {}
    zone = dt_util.DEFAULT_TIME_ZONE
    epoch = canonical_period_start("total", now)
    if not grouped:
        return result
    today = dt_util.as_local(now).date()
    first_day = max(min(grouped), today - timedelta(days=401))
    if epoch is not None:
        first_day = max(first_day, dt_util.as_local(epoch).date())
    for offset in range(max(0, (today - first_day).days)):
        day = first_day + timedelta(days=offset)
        rows = grouped.get(day, ())
        start = datetime.combine(day, time.min, zone).astimezone(timezone.utc)
        end = datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(timezone.utc)
        if epoch is not None and start < epoch:
            continue
        reasons = set()
        if len(rows) != (end - start) // timedelta(hours=1):
            reasons.add("missing_completed_hours")
        if practical is not None:
            bills = [row["indicative_bill"] for row in rows]
            bill_reasons = reasons | {failure for failure, _ in bills if failure}
            daily_bill = None
            if not bill_reasons:
                hourly = [value for _, value in bills]
                daily_bill = tuple(sum(row[i] for row in hourly if row[i] is not None)
                                   for i in range(6)) + tuple(
                    sum(row[i] is not None for row in hourly) for i in (4, 5)
                )
            practical[day] = (tuple(sorted(bill_reasons)), daily_bill)
        if any(row["import"][1] is None or row["export"][1] is None for row in rows):
            reasons.add("grid_or_tariff_evidence_incomplete")
        if any(row["solar"][1] is None or row["battery"][1] is None for row in rows):
            reasons.add("qualified_home_delivery_incomplete")
        no_storage = all(row["no_storage_activity"] and row["battery"][0] == 0 for row in rows)
        value = sum(row["solar"][1] + row["export"][1] for row in rows) if not reasons and no_storage else None
        result[day] = (tuple(sorted(reasons)), value)
    return result


def qualify_payback(settings, days, now, investment, annual_maintenance):
    """Model an unchanged-load, no-system bill only on evidenced no-storage days."""
    try:
        commissioned = date.fromisoformat(str(settings.get("commissioning_date")))
    except ValueError:
        commissioned = None
    reasons = Counter()
    qualified = 0
    scenario_days = {}
    for day, (failures, value) in days.items():
        if commissioned is not None and day < commissioned:
            reasons["before_commissioning"] += 1
            continue
        if failures:
            reasons.update(failures)
            continue
        qualified += 1
        if value is None:
            reasons["storage_cost_origin_or_topology_unverified"] += 1
        else:
            scenario_days[day] = value

    output = {
        "evidence_days": qualified,
        "rejection_days_by_reason": dict(sorted(reasons.items())),
        "indicative_evidence_days": len(scenario_days),
        "required_observation_days": REQUIRED_DAYS,
        "annualized_indicative_benefit": None,
        "indicative_simple_payback_years": None,
        "indicative_break_even_date": None,
        "indicative_recovered_value": None,
        "indicative_recovered_percent": None,
    }
    today = dt_util.as_local(now).date()
    if commissioned is not None and commissioned <= today:
        output["elapsed_days_since_commissioning"] = (today - commissioned).days
    window = [today - timedelta(days=index) for index in range(1, REQUIRED_DAYS + 1)]
    if (not settings.get("enabled") or commissioned is None or not investment
            or commissioned > window[-1] or any(day not in scenario_days for day in window)):
        return output
    maintenance = annual_maintenance or 0.0
    annual = sum(scenario_days[day] for day in window) - maintenance
    output["annualized_indicative_benefit"] = round(annual, 2)
    if annual > 0:
        years = investment / annual
        if isfinite(years):
            output["indicative_simple_payback_years"] = round(years, 2)
            # Remaining investment is projected from evidenced recovery only.
            recovered = min(investment, annual)
            output["indicative_recovered_value"] = round(recovered, 2)
            output["indicative_recovered_percent"] = round(100 * recovered / investment, 2)
            remaining_days = (investment - recovered) / annual * REQUIRED_DAYS
            if remaining_days < (date.max - today).days:
                from math import ceil
                output["indicative_break_even_date"] = (today + timedelta(days=ceil(remaining_days))).isoformat()
    return output
