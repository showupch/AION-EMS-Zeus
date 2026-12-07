"""Conservative, explicitly modelled hourly Heat Pump source allocation.

Uses hourly Recorder statistics with complete, synchronized power means.
Never claims direct appliance source metering or PV origin of battery discharge.
"""
from __future__ import annotations

from math import isfinite


def _number(value):
    try:
        result = float(value)
        return result if isfinite(result) else None
    except (TypeError, ValueError):
        return None


def _timestamp(value):
    from homeassistant.util import dt as dt_util
    if isinstance(value, (int, float)):
        return dt_util.utc_from_timestamp(value)
    if isinstance(value, str):
        parsed = dt_util.parse_datetime(value)
        return dt_util.as_utc(parsed) if parsed else None
    return dt_util.as_utc(value) if value else None


def _hourly(points, unit):
    """Return UTC hour -> nonnegative W, without filling missing hours."""
    result = {}
    if unit not in ("W", "kW"):
        return result
    factor = 1000.0 if unit == "kW" else 1.0
    for point in points or []:
        at = _timestamp(point.get("start"))
        val = _number(point.get("mean"))
        if at is None or val is None or val < -0.01:
            continue
        if at.minute != 0:
            continue
        result[at.replace(minute=0, second=0, microsecond=0)] = max(0.0, val * factor)
    return result


def allocate_month(statistics, ids, units, start, end, measured_kwh, diagnostics=None):
    """Return allocation only for strong synchronized evidence.

    The model distributes each hour's measured house source mix
    proportionally across house loads. Battery energy is counted as local
    supply but NOT attributed to PV. Coverage and energy reconciliation
    must both pass; otherwise leave every allocation Unavailable.
    """
    from datetime import timedelta
    keys = ("hp", "house", "solar", "import", "export", "charge", "discharge")
    if diagnostics is not None:
        diagnostics.update({"status": "checking", "required_sources": list(keys),
                            "missing_sources": [k for k in keys if not ids.get(k)]})
    if any(not ids.get(k) for k in keys):
        if diagnostics is not None: diagnostics["status"] = "missing_mapping"
        return None
    series = {k: _hourly(statistics.get(ids[k]), units.get(k)) for k in keys}
    duration = (end - start).total_seconds() / 3600
    if diagnostics is not None:
        diagnostics.update({"expected_hours": round(duration, 2),
                            "source_hours": {k: len(series[k]) for k in keys},
                            "missing_hours": 0, "balance_failed_hours": 0,
                            "hp_house_failed_hours": 0, "available_failed_hours": 0})
    if duration <= 0 or measured_kwh is None or measured_kwh <= 0:
        if diagnostics is not None: diagnostics["status"] = "invalid_period_or_consumption"
        return None
    total_hp = total_grid = total_pv = total_battery = 0.0
    matched = 0
    grid_hourly = []
    t = start.replace(minute=0, second=0, microsecond=0)
    while t < end:
        if t >= start:
            if not all(t in series[k] for k in keys):
                if diagnostics is not None: diagnostics["missing_hours"] += 1
                t += timedelta(hours=1)
                continue
            hp, house, solar, imp, exp, charge, discharge = (series[k][t] for k in keys)
            if house <= 0 or hp > house * 1.10:
                if diagnostics is not None: diagnostics["hp_house_failed_hours"] += 1
            elif abs((solar + imp + discharge) - (house + exp + charge)) > max(250.0, house * 0.20):
                if diagnostics is not None: diagnostics["balance_failed_hours"] += 1
            else:
                # Sources used by the house after battery charging and export.
                direct_pv = max(0.0, solar - charge - exp)
                available = direct_pv + imp + discharge
                if available <= 0 or abs(available - house) > max(250.0, house * 0.20):
                    if diagnostics is not None: diagnostics["available_failed_hours"] += 1
                else:
                    factor = min(1.0, house / available)
                    total_hp += hp / 1000
                    grid_hour = hp * (imp * factor / house) / 1000
                    total_grid += grid_hour
                    grid_hourly.append((t, grid_hour))
                    total_pv += hp * (direct_pv * factor / house) / 1000
                    total_battery += hp * (discharge * factor / house) / 1000
                    matched += 1
        t += timedelta(hours=1)
    if diagnostics is not None:
        diagnostics.update({"matched_hours": matched, "coverage_percent": round(100 * matched / duration, 1),
                            "power_derived_hp_kwh": round(total_hp, 3), "measured_hp_kwh": round(measured_kwh, 3)})
    if matched / max(1, duration) < 0.90 or total_hp <= 0:
        if diagnostics is not None: diagnostics["status"] = "insufficient_synchronized_coverage"
        return None
    # Prevent power-derived allocations being attached to a different HP meter.
    if diagnostics is not None:
        diagnostics["hp_energy_disagreement_percent"] = round(100 * abs(total_hp - measured_kwh) / measured_kwh, 1)
    if abs(total_hp - measured_kwh) / measured_kwh > 0.15:
        if diagnostics is not None: diagnostics["status"] = "hp_energy_mismatch"
        return None
    if diagnostics is not None: diagnostics["status"] = "allocated"
    scale = measured_kwh / total_hp
    grid = total_grid * scale
    pv = total_pv * scale
    battery = total_battery * scale
    return {
        "pv_share": round(100 * pv / measured_kwh, 1),
        "grid_share": round(100 * grid / measured_kwh, 1),
        "self_sufficiency": round(100 * (pv + battery) / measured_kwh, 1),
        "allocated_grid_kwh": round(grid, 3),
        "allocated_grid_hourly": [(stamp.isoformat(), round(kwh * scale, 6)) for stamp, kwh in grid_hourly],
        "battery_share": round(100 * battery / measured_kwh, 1),
        "unallocated_share": round(max(0.0, 100.0 - 100.0 * (pv + battery + grid) / measured_kwh), 1),
        "evidence_coverage_percent": round(100 * matched / duration, 1),
        "all_hours_matched": matched == duration,
        "attribution_method": "Modelled proportional allocation from synchronized hourly Recorder means",
    }


def apply_registered_allocation(row, matches):
    """Apply the same absolute hourly allocations as Registered Device Economics."""
    energy = row["consumption_kwh"]
    row["allocation_status"] = "Equivalent whole-unit allocation unavailable"
    if not matches or any(item.get("energy_coverage") != "period_total" for item in matches):
        return
    # Keep the independent consumption path and reject mismatched meter scope.
    if abs(energy - sum(item["energy_kwh"] for item in matches)) > .003 * len(matches):
        row["allocation_status"] = "Monthly meter total differs from attribution meter total"
        return
    amounts = {key: sum(item[key + "_kwh"] for item in matches)
               for key in ("solar", "battery", "grid")}
    residual = sum(item["unknown_source_kwh"] for item in matches)
    if energy > 0:
        for key, amount in (("pv", amounts["solar"]), ("battery", amounts["battery"]),
                            ("grid", amounts["grid"]), ("unallocated", residual),
                            ("self_sufficiency", amounts["solar"] + amounts["battery"])):
            row[key if key == "self_sufficiency" else key + "_share"] = round(100 * amount / energy, 1)
    totals = [item["finance"] for item in matches]
    covered = [item["covered_grid_cost"] for item in totals if item["covered_grid_cost"] is not None]
    row.update(
        allocation_status="Shared registered-device hourly allocation",
        covered_grid_cost=round(sum(covered), 4) if covered else None,
        priced_grid_kwh=sum(item["priced_grid_kwh"] for item in totals),
        unpriced_grid_kwh=sum(item["unpriced_grid_kwh"] for item in totals),
        cost=round(sum(item["grid_cost"] for item in totals), 4)
        if all(item["grid_cost"] is not None for item in totals) else None,
        cost_status="; ".join(dict.fromkeys(item["cost_status"] for item in totals)),
    )



def monthly_cost_totals(elapsed):
    """Keep covered cost when another elapsed month lacks financial evidence."""
    covered = [row["covered_grid_cost"] for row in elapsed if row.get("covered_grid_cost") is not None]
    complete = bool(elapsed) and all(row.get("cost") is not None for row in elapsed)
    allocated = any(row.get("grid_share") is not None or row.get("covered_grid_cost") is not None
                    for row in elapsed)
    return {
        "covered_grid_cost": round(sum(covered), 4) if covered else None,
        "cost": round(sum(row["cost"] for row in elapsed), 2) if complete else None,
        "priced_grid_kwh": sum(row.get("priced_grid_kwh") or 0 for row in elapsed) if covered else None,
        "unpriced_grid_kwh": sum(row.get("unpriced_grid_kwh") or 0 for row in elapsed) if covered else None,
        "source_allocation_partial": allocated and any(
            row.get("grid_share") is None and row.get("consumption_kwh") != 0
            or (row.get("unallocated_share") or 0) > 0 for row in elapsed
        ),
    }
