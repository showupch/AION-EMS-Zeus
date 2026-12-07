"""Indicative billed-energy counterfactual, separate from verified payback."""

from collections import Counter
from datetime import date, timedelta
from math import ceil, isfinite
from statistics import fmean

from homeassistant.util import dt as dt_util

from .measurement_evidence import energy_value, finite_number

MINIMUM_DAYS = 28
MINIMUM_SEASON_DAYS = 14
SEASONS = (("winter", 90), ("spring", 92), ("summer", 92), ("autumn", 91))


def bill_interval(meter, rates):
    """Require independent house and grid counters and matched signed prices."""
    if meter.get("house_conflicts") or meter.get("other_generation_possible"):
        return "topology_unqualified", None
    house, imported, exported = (energy_value(meter.get(f"{role}_energy_kwh"))
                                 for role in ("house", "grid_import", "grid_export"))
    if None in (house, imported, exported):
        return "boundary_meter_missing", None
    buy, sell = map(finite_number, rates)
    if buy is None or sell is None:
        return "dated_tariff_missing", None
    baseline = house * buy
    cost = imported * buy
    credit = exported * sell
    benefit = baseline - cost + credit
    if not isfinite(benefit):
        return "nonfinite_bill", None
    charge = energy_value(meter.get("battery_charge_energy_kwh"))
    discharge = energy_value(meter.get("battery_discharge_energy_kwh"))
    solar = energy_value(meter.get("solar_energy_kwh"))
    # Attribution is deliberately narrower than bill qualification. These are
    # conditional diagnostics, not adjustments added to or deducted from benefit.
    grid_charge = opportunity = None
    if charge == 0:
        grid_charge = opportunity = 0.0
    elif charge is not None and discharge == 0:
        if solar == 0 and charge <= imported and exported == 0:
            grid_charge = charge * buy
        if imported == 0 and solar is not None and charge <= solar:
            opportunity = charge * sell
    return None, (benefit, baseline, cost, credit, grid_charge, opportunity)


def estimate_payback(settings, days, now, investment, maintenance):
    """Report only observed-day recovery and forward seasonal scenarios."""
    today = dt_util.as_local(now).date()
    try:
        commissioned = date.fromisoformat(str(settings.get("commissioning_date")))
    except ValueError:
        commissioned = None
    result = {
        "minimum_observation_days": MINIMUM_DAYS,
        "minimum_days_per_season": MINIMUM_SEASON_DAYS,
        "qualified_days": 0, "eligible_days": 0, "annualized_benefit": None,
        "annualized_benefit_range": None, "estimated_recovered_value": None,
        "simple_payback_years": None, "break_even_date": None,
        "annual_maintenance": maintenance or 0.0,
        "status": "commissioning_date_required",
    }
    if not settings.get("enabled") or not investment or investment < 0:
        result["status"] = "investment_not_configured"
        return result
    if commissioned is None or commissioned > today:
        return result
    scoped = {day: evidence for day, evidence in days.items() if commissioned <= day < today}
    qualified = {day: record for day, (failures, record) in scoped.items() if not failures}
    count = len(qualified)
    result.update(qualified_days=count, eligible_days=len(scoped), status="collecting",
                  rejected_days_by_reason=dict(Counter(reason for failures, _ in scoped.values() for reason in failures)))
    if not count:
        return result
    result.update(evidence_start=min(qualified).isoformat(), evidence_end=max(qualified).isoformat())
    maintenance = maintenance or 0.0
    totals = [sum(row[index] for row in qualified.values() if row[index] is not None) for index in range(6)]
    recovered = totals[0] - maintenance * count / 365
    result.update(evidenced_net_benefit=round(recovered, 2),
                  estimated_recovered_value=round(min(investment, max(0, recovered)), 2),
                  observed_grid_only_baseline=round(totals[1], 2),
                  observed_grid_import_cost=round(totals[2], 2),
                  observed_export_credit=round(totals[3], 2))
    for index, key in ((4, "grid_charging_cost"), (5, "potential_solar_export_opportunity_cost")):
        coverage = sum(row[index + 2] > 0 for row in qualified.values())
        result[f"{key}_covered_hours"] = coverage
        result[key] = round(totals[index], 2) if coverage else None
    seasonal = {name: [] for name, _ in SEASONS}
    for day, row in qualified.items():
        seasonal[SEASONS[(day.month % 12) // 3][0]].append(row[0])
    result["seasonal_days"] = {key: len(values) for key, values in seasonal.items()}
    if count < MINIMUM_DAYS:
        return result

    pooled = [row[0] for row in qualified.values()]
    projection = lower = upper = 0.0
    extrapolated = []
    for season, weight in SEASONS:
        values = seasonal[season]
        if len(values) >= MINIMUM_SEASON_DAYS:
            projection += weight * fmean(values)
            lower += weight * min(values)
            upper += weight * max(values)
        else:
            extrapolated.append(season)
            projection += weight * fmean(pooled)
            lower += weight * min(0, *pooled)
            upper += weight * max(0, *pooled)
    annual = projection - maintenance
    result.update(status="indicative", extrapolated_seasons=extrapolated,
                  annualized_benefit=round(annual, 2),
                  annualized_benefit_range=[round(lower-maintenance, 2), round(upper-maintenance, 2)])
    if annual > 0:
        result["simple_payback_years"] = round(investment / annual, 2)
        if recovered < investment:
            remaining = (investment - recovered) / annual * 365
            if remaining <= (date.max - today).days:
                result["break_even_date"] = (today + timedelta(days=ceil(remaining))).isoformat()
    return result
