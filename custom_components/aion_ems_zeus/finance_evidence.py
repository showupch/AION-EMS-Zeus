"""Price measured intervals without extending tariffs or evidence beyond their scope."""

from collections import Counter
from math import ulp
from datetime import datetime, timedelta, timezone

from homeassistant.util import dt as dt_util

from .finance_practical_payback import bill_interval
from .finance_reconstruction import priced_bounds
from .measurement_evidence import energy_value, finite_number
from .period_authority import canonical_period_windows


def qualified_gross_flows(energy):
    return tuple(amount for amount, _ in gross_flow_evidence(energy))


def gross_flow_evidence(energy):
    """Qualify observed delivery or a uniquely determined metered balance."""
    solar = energy_value(energy.get("solar_energy_kwh"))
    discharge = energy_value(energy.get("battery_discharge_energy_kwh"))
    house = energy_value(energy.get("house_energy_kwh"))
    imported = energy_value(energy.get("grid_import_energy_kwh"))
    exported = energy_value(energy.get("grid_export_energy_kwh"))
    charge = energy_value(energy.get("battery_charge_energy_kwh"))
    other = energy.get("other_generation_possible", False)

    direct = 0.0 if solar == 0 else None
    battery = 0.0 if discharge == 0 else None
    complete = None not in (solar, discharge, house, imported, exported, charge)
    residual = solar + discharge + imported - house - exported - charge if complete else None

    def classify(source, amount, reason):
        if amount is not None:
            return amount, "qualified_meter"
        return None, "source_counter_missing" if source is None else reason

    if complete and not other and abs(residual) > .05:
        return (classify(solar, direct, "energy_balance_mismatch"),
                classify(discharge, battery, "energy_balance_mismatch"))


    if charge == 0:
        if solar is not None:
            if exported == 0:
                direct = solar
            elif exported is not None and discharge == 0 and imported == 0 and not other and solar >= exported:
                direct = solar - exported
        if discharge is not None and exported == 0:
            battery = discharge

    if house is not None:
        if direct is not None and direct > house:
            direct = None
        if battery is not None and battery > house:
            battery = None
        if None not in (direct, battery) and direct + battery > house:
            return (classify(solar, 0.0 if solar == 0 else None, "delivery_exceeds_house_total"),
                    classify(discharge, 0.0 if discharge == 0 else None, "delivery_exceeds_house_total"))

    # An hourly source can supply at most its total or the home demand, and
    # must supply anything the other measured sources cannot cover.
    def resolve(source, amount, alternatives):
        if amount is not None or source is None:
            return classify(source, amount, "source_counter_missing")
        if house is not None and charge == 0 and exported == 0 and source > house:
            return None, "delivery_exceeds_house_total"
        if other:
            return None, "alternate_generation_possible"
        if complete and abs(residual) <= 1e-8:
            lower = max(0.0, house - alternatives)
            upper = min(house, source)
            if abs(upper - lower) <= 1e-8:
                return upper, "qualified_unique_balance"
            return None, "ambiguous_source_allocation"
        if charge is None or exported is None:
            return None, "charge_or_export_counter_missing"
        if complete:
            return None, "nonzero_residual_prevents_balance_inference"
        return None, "incomplete_balance_with_competing_sinks"

    return (resolve(solar, direct, discharge + imported if complete else None),
            resolve(discharge, battery, solar + imported if complete else None))


GROSS_FINANCE_FIELDS = (("solar", "direct_solar_value"), ("battery", "battery_support_value"))
NET_EVIDENCE_REASON = (
    "Net benefit requires matched charging costs, storage losses, export opportunity costs "
    "and a verified no-system baseline."
)


def financial_indicators(values):
    """Separate energy-bill arithmetic from gross avoided import value."""
    cost = values.get("grid_cost")
    revenue = values.get("export_revenue")
    gross_parts = [
        values.get(field) if values.get(field) is not None else values.get(f"covered_{field}")
        for _, field in GROSS_FINANCE_FIELDS
    ]
    return {
        "net_grid_energy_expenditure": round(cost - revenue, 4) if None not in (cost, revenue) else None,
        "covered_gross_energy_benefit": (round(sum(value for value in gross_parts if value is not None), 4)
                                         if any(value is not None for value in gross_parts) else None),
        "gross_energy_benefit_complete": all(values.get(field) is not None for _, field in GROSS_FINANCE_FIELDS),
    }



def price_interval(rows, rate_for_interval, now, source, *, extended=False):
    """Keep priced subtotals distinct from complete-period amounts."""
    indexed = {}
    for row in rows:
        try:
            stamp = datetime.fromisoformat(str(row.get("start")))
        except (AttributeError, ValueError):
            continue
        if stamp.tzinfo is None:
            continue
        stamp = stamp.astimezone(timezone.utc)
        if stamp.minute or stamp.second or stamp.microsecond:
            continue
        indexed[stamp] = row if stamp not in indexed else {}
    finish = now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    priced = {}
    for stamp, row in indexed.items():
        if stamp >= finish:
            continue
        rates = rate_for_interval(stamp)
        meter = row.get("gross_meter_evidence") or {}
        (direct, solar_reason), (battery, battery_reason) = gross_flow_evidence(meter)
        priced_reasons = (solar_reason, battery_reason)
        priced[stamp] = {
            key: (amount, amount * rate) if amount is not None and rate is not None else (amount, None)
            for key, amount, rate in (
                ("import", energy_value(row.get("grid_import_energy_kwh")), finite_number(rates[0])),
                ("export", energy_value(row.get("grid_export_energy_kwh")), finite_number(rates[1])),
                ("demand", energy_value(meter.get("house_energy_kwh")) if not meter.get("house_conflicts") else None, finite_number(rates[0])),
                ("solar", direct, finite_number(rates[0])),
                ("battery", battery, finite_number(rates[0])),
            )
        }
        if extended:
            priced[stamp]["indicative_bill"] = bill_interval(meter, rates)
            priced[stamp]["reconstruction"] = priced_bounds(meter, finite_number(rates[0]))
            priced[stamp]["no_storage_activity"] = (
                not meter.get("other_generation_possible") and not meter.get("house_conflicts")
                and all(energy_value(meter.get(key)) == 0 for key in (
                    "battery_charge_energy_kwh", "battery_discharge_energy_kwh"))
                and priced[stamp]["reconstruction"][0] == "conditional_estimate_bounds"
            )
        priced[stamp]["gross_flow_reasons"] = priced_reasons
        priced[stamp]["source_meter_presence"] = (
            energy_value(meter.get("solar_energy_kwh")) is not None,
            energy_value(meter.get("battery_discharge_energy_kwh")) is not None,
        )
    result = {}
    for name, window in canonical_period_windows(now).items():
        start = window.start.astimezone(timezone.utc) if window.start else None
        expected = int((finish-start).total_seconds() // 3600) if start and not (start.minute or start.second or start.microsecond) else 0
        scoped = [(stamp,row) for stamp,row in priced.items() if start is None or stamp >= start]
        period = [row for _,row in scoped]
        output = {"evidence_source": source, "completed_hours_expected": max(0, expected),
                  "period_start": window.as_dict()["start"],
                  "completed_through": finish.isoformat()}
        for key, cost in (("import", "grid_cost"), ("export", "export_revenue"), ("demand", "grid_only_consumption_value"), *GROSS_FINANCE_FIELDS):
            amounts = [(energy, value) for row in period for energy, value in [row[key]] if value is not None]
            subtotal = sum(value for _, value in amounts) if amounts else None
            coverage_complete = bool(expected > 0 and len(amounts) == expected)
            output[f"{key}_priced_hours"] = len(amounts)
            output[f"{key}_priced_kwh"] = round(sum(energy for energy, _ in amounts), 4) if amounts else None
            unpriced = [energy for row in period for energy, value in [row[key]]
                        if energy is not None and value is None]
            output[f"{key}_unpriced_observed_kwh"] = round(sum(unpriced), 4) if unpriced else None
            coverage_percent = round(100 * len(amounts) / expected, 1) if expected > 0 else None
            if coverage_percent is not None and not coverage_complete:
                coverage_percent = min(99.9, coverage_percent)
            output[f"{key}_hour_coverage_percent"] = coverage_percent
            output[f"{key}_coverage_complete"] = coverage_complete
            output[f"covered_{cost}"] = round(subtotal, 4) if subtotal is not None else None
            output[cost] = output[f"covered_{cost}"] if coverage_complete else None
        output["coverage_complete"] = output["import_coverage_complete"] and output["export_coverage_complete"]
        for index, (key, cost) in enumerate(GROSS_FINANCE_FIELDS):
            measured = sum(row["source_meter_presence"][index] for row in period)
            observed = sum(row[key][0] is not None for row in period)
            priced_count = output[f"{key}_priced_hours"]
            output[f"{key}_measured_source_hours"] = measured
            output[f"{key}_qualified_hours"] = observed
            reasons = Counter(
                "matching_import_tariff_missing" if row[key][0] is not None and row[key][1] is None
                else row["gross_flow_reasons"][index]
                for row in period
            )
            if expected > len(period):
                reasons["no_hourly_finance_row"] = expected - len(period)
            output[f"{key}_interval_outcomes"] = dict(sorted(reasons.items()))
            output[f"{key}_value_reason"] = (
                "Complete qualified gross avoided import value" if output[cost] is not None else
                "No qualified home-directed meter intervals" if not measured else
                "Measured source present, but home delivery is ambiguous or unsynchronized" if not observed else
                "No matching import tariff for qualified intervals" if not priced_count else
                "Some qualified intervals lack a matching import tariff" if priced_count < observed else
                "Home-directed meter coverage is incomplete for this period"
            )
        matched = [row["import"][1] - row["export"][1] for row in period
                   if row["import"][1] is not None and row["export"][1] is not None]
        output["covered_net_grid_energy_expenditure"] = round(sum(matched), 4) if matched else None
        output["net_grid_matched_hours"] = len(matched)
        output.update(financial_indicators(output))
        output["net_benefit_reason"] = NET_EVIDENCE_REASON
        solar_value = output["direct_solar_value"]
        battery_value = output["battery_support_value"]
        output["avoided_import_value"] = (round(solar_value + battery_value, 4)
                                          if None not in (solar_value, battery_value) else None)
        groups = {}
        for stamp, row in scoped:
            day = dt_util.as_local(stamp).date().isoformat()
            label = day[:7] if name in ("year", "total") else day
            group = groups.setdefault(label, {"label": label, "cost": None, "income": None,
                                            "cost_hours": 0, "income_hours": 0, "matched_balance": None})
            cost, income = row["import"][1], row["export"][1]
            if cost is not None and income is not None:
                group["matched_balance"] = (group["matched_balance"] or 0) + income - cost
            for key, column in (("import", "cost"), ("export", "income")):
                value = row[key][1]
                if value is not None:
                    group[column] = (group[column] or 0) + value
                    group[f"{column}_hours"] += 1
        output["chart"] = [groups[key] for key in sorted(groups) if
                           groups[key]["cost"] is not None or groups[key]["income"] is not None]
        output["chart_partial"] = bool(output["chart"] and not output["coverage_complete"])
        if extended:
            estimates = [row["reconstruction"][1] for row in period if row["reconstruction"][1] is not None]
            output["historical_reconstruction"] = {
                "method": "Conditional gross bounds from synchronized counters; arithmetic precision only",
                "priced_hours": len(estimates),
                "outcomes": dict(Counter(row["reconstruction"][0] for row in period)),
                "covered_value_bounds": {
                    key: [round(sum(item[key][index] for item in estimates), 4) for index in range(2)]
                    for key in ("solar", "battery", "local")
                } if estimates else None,
            }
        result[name] = output
    if extended:
        from .finance_payback import summarize_days

        practical = {}
        result["_payback_days"] = summarize_days(priced, now, practical=practical)
        result["_practical_payback_days"] = practical
    return result


def fixed_today_values(energy, import_rate, export_rate, standing):
    imp = energy_value(energy.get("grid_import_energy_kwh"))
    exp = energy_value(energy.get("grid_export_energy_kwh"))
    buy, sell = finite_number(import_rate), finite_number(export_rate)
    direct_solar, battery = qualified_gross_flows(energy)
    grid_cost = imp*buy if imp is not None and buy is not None else None
    revenue = exp*sell if exp is not None and sell is not None else None
    solar_value = direct_solar*buy if direct_solar is not None and buy is not None else None
    battery_value = battery*buy if battery is not None and buy is not None else None
    values = {
        "grid_cost": grid_cost, "export_revenue": revenue,
        "grid_only_consumption_value": projected_value(energy.get("house_energy_kwh"), buy),
        "direct_solar_value": solar_value,
        "battery_support_value": battery_value, "direct_solar_kwh": direct_solar,
        "battery_support_kwh": battery, "standing_cost": standing,
        "avoided_import_value": solar_value+battery_value if None not in (solar_value, battery_value) else None,
        "net_benefit": None,
        "net_grid_cashflow": revenue-grid_cost-standing if None not in (revenue, grid_cost, standing) else None,
        "pricing_basis": "current_fixed_tariff_estimate",
        "grid_import_kwh": imp, "grid_export_kwh": exp,
        "battery_charge_cost": None, "battery_loss_kwh": None,
        "battery_net_savings": None,
        "battery_financial_reason": "Charging origin and storage loss are not established",
        "solar_value_reason": ("No qualified direct solar delivery to household load" if direct_solar is None
                               else "Import tariff unavailable" if buy is None else "Current fixed-rate estimate"),
        "battery_value_reason": ("No qualified battery delivery to household load" if battery is None
                                 else "Import tariff unavailable" if buy is None else "Current fixed-rate estimate"),
        "net_benefit_reason": NET_EVIDENCE_REASON,
    }
    result = {key: round(value, 4) if isinstance(value, (float, int)) else value for key, value in values.items()}
    result.update(financial_indicators(values))
    return result


def allocated_grid_cost(allocation, rate_for_hour):
    """Price a complete device allocation, preserving signed and zero rates."""
    rows = allocation.get("allocated_grid_hourly", [])
    if not rows or allocation.get("all_hours_matched") is not True or finite_number(allocation.get("unallocated_share")) != 0:
        return None
    values = []
    stamps = set()
    for timestamp, kwh in rows:
        try:
            stamp = datetime.fromisoformat(timestamp)
        except (TypeError, ValueError):
            return None
        if stamp.tzinfo is None or stamp in stamps:
            return None
        stamps.add(stamp)
        rate, energy = finite_number(rate_for_hour(stamp)), energy_value(kwh)
        if rate is None or energy is None:
            return None
        values.append(rate * energy)
    return round(sum(values), 4)


def fixed_projection_rates(finance):
    """A configured, signed flat rate may price a hypothetical future amount."""
    if not finance.get("configured", finance.get("enabled")) or finance.get("tariff_mode", "fixed") != "fixed":
        return None, None
    return finite_number(finance.get("import_tariff")), finite_number(finance.get("export_tariff"))


def projected_value(energy, rate):
    """Return an unrounded hypothetical amount with explicit evidence absence."""
    quantity = energy_value(energy)
    return quantity * rate if quantity is not None and rate is not None else None


def device_import_pricer(config, now):
    """Price a complete elapsed hour using dated installation tariff evidence."""
    from bisect import bisect_right

    mode = config.get("tariff_mode", "fixed")
    reason = "No timestamped import tariff covers the allocated grid energy"
    if not config.get("enabled"):
        return lambda _: None, "Import tariff is not configured"
    if mode in ("fixed", "time_of_use"):
        rates = schedule_tariff_pricer(config, now)
        return lambda stamp: rates(stamp)[0], reason

    slots = []
    if mode == "dynamic":
        for row in config.get("dynamic_prices") or []:
            if not isinstance(row, dict):
                continue
            try:
                start = datetime.fromisoformat(str(row.get("start")))
                end = datetime.fromisoformat(str(row.get("end")))
            except ValueError:
                continue
            rate = finite_number(row.get("price_per_kwh"))
            if start.tzinfo is not None and end.tzinfo is not None and end > start and rate is not None:
                slots.append((start, end, rate))
    slots.sort()
    if not slots or any(left[1] > right[0] for left, right in zip(slots, slots[1:])):
        return lambda _: None, "Timestamped import rate intervals are missing or ambiguous"
    starts = [slot[0] for slot in slots]

    def price(stamp):
        index = bisect_right(starts, stamp) - 1
        if index >= 0 and slots[index][1] >= stamp + timedelta(hours=1):
            return slots[index][2]
        return None

    return price, reason


def device_grid_finance(energy, grid, unallocated, priced_kwh, subtotal, complete_energy, reason):
    """Keep covered allocation costs and complete-period results distinct."""
    if energy is None:
        reason = "Device consumption unavailable"
    elif unallocated > 1e-9:
        reason = "Source allocation incomplete"
    elif not complete_energy:
        reason = "Full-period meter evidence unavailable"
    complete = complete_energy and energy is not None and unallocated <= 1e-9 and grid - priced_kwh <= 1e-9
    return {
        "covered_grid_cost": round(subtotal, 4) if priced_kwh or complete else None,
        "grid_cost": round(subtotal, 4) if complete else None,
        "priced_grid_kwh": round(priced_kwh, 4) if energy is not None else None,
        "unpriced_grid_kwh": round(max(0, grid - priced_kwh), 4) if energy is not None else None,
        "tariff_coverage_percent": round(100 * priced_kwh / grid, 1) if grid else None,
        "source_allocation_percent": round(100 * (energy - unallocated) / energy, 1) if energy else None,
        "cost_status": "Complete estimated grid allocation cost" if complete else reason,
    }


def retain_fixed_tariff_history(previous, changed_at):
    """Close an existing evidenced fixed interval on an authorized config change."""
    history = list(previous.get("fixed_tariff_history") or [])
    if previous.get("enabled") and previous.get("tariff_mode", "fixed") == "fixed" and previous.get("saved_at"):
        history.append({key: previous.get(key) for key in
                        ("saved_at", "currency", "import_tariff", "export_tariff")} |
                       {"valid_until": changed_at})
    return history


def _tariff_minutes(periods):
    rates = [None] * 1440
    seen = set()
    for row in periods:
        try:
            begin = row.get("start_minute")
            end = row.get("end_minute")
            if begin is None or end is None:
                begin = _clock_minute(row["start"])
                end = _clock_minute(row["end"])
            if not 0 <= begin < 1440 or not 0 <= end < 1440 or begin == end:
                continue
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
        value = finite_number(row.get("import_tariff"))
        length = (end - begin) % 1440
        for offset in range(length):
            minute = (begin + offset) % 1440
            rates[minute] = None if minute in seen else value
            seen.add(minute)
    return rates


def _clock_minute(clock):
    hour, minute = (int(part) for part in clock.split(":"))
    if not 0 <= hour < 24 or not 0 <= minute < 60:
        raise ValueError("Invalid tariff clock")
    return hour * 60 + minute


def _scheduled_hour_rate(stamp, minutes, zone):
    local = stamp.astimezone(zone)
    last = (stamp + timedelta(minutes=59)).astimezone(zone)
    minute = local.hour * 60 + local.minute
    if local.utcoffset() == last.utcoffset():
        values = (minutes + minutes[:59])[minute:minute + 60] if minute > 1380 else minutes[minute:minute + 60]
    else:
        clocks = [(stamp + timedelta(minutes=offset)).astimezone(zone) for offset in range(60)]
        values = [minutes[clock.hour * 60 + clock.minute] for clock in clocks]
    return values[0] if values.count(values[0]) == len(values) else None


def schedule_tariff_pricer(config, now, *, legacy_today=False, prospective_from=None):
    """Build one signed import/export authority for date-bound fixed and TOU."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    zone = dt_util.DEFAULT_TIME_ZONE
    versions = []
    current = {**config, "valid_until": (config.get("valid_until") if prospective_from else None) or now.isoformat()}
    candidates = [*(config.get("fixed_tariff_history") or []),
                  *(config.get("tariff_schedule_history") or []), current]
    for row in candidates:
        if not isinstance(row, dict) or (row.get("currency") or "CHF") != (config.get("currency") or "CHF"):
            continue
        mode = row.get("tariff_mode", "fixed")
        if mode not in ("fixed", "time_of_use"):
            continue
        try:
            start = datetime.fromisoformat(str(row.get("effective_from") or row.get("saved_at")))
        except ValueError:
            if row is not current or not (prospective_from is not None or (mode == "time_of_use" and legacy_today)):
                continue
            start = prospective_from or dt_util.start_of_local_day(now)
        try:
            end = datetime.fromisoformat(str(row["valid_until"]))
            version_zone = ZoneInfo(row["tariff_timezone"]) if row.get("tariff_timezone") else zone
        except (KeyError, TypeError, ValueError, ZoneInfoNotFoundError):
            continue
        if start.tzinfo is None or end.tzinfo is None or start >= end:
            continue
        buy = (_tariff_minutes(row.get("tou_periods") or []) if mode == "time_of_use"
               else finite_number(row.get("import_tariff")))
        versions.append((start, min(end, now), buy, finite_number(row.get("export_tariff")), version_zone))

    def rates(stamp):
        stamp = stamp.astimezone(timezone.utc)
        end = stamp + timedelta(hours=1)
        matching = [version for version in versions if version[0] < end and version[1] > stamp]
        if len(matching) != 1 or matching[0][0] > stamp or matching[0][1] < end:
            return None, None
        _, _, buy, sell, version_zone = matching[0]
        return (_scheduled_hour_rate(stamp, buy, version_zone) if isinstance(buy, list) else buy), sell

    return rates


def close_tariff_schedule(previous, valid_until):
    """Retain the old configured tariff without manufacturing its start."""
    history = list(previous.get("tariff_schedule_history") or [])
    start = previous.get("effective_from") or previous.get("saved_at")
    if previous.get("enabled") and previous.get("tariff_mode", "fixed") in ("fixed", "time_of_use") and start:
        try:
            begin = datetime.fromisoformat(str(start))
        except ValueError:
            return history
        if begin.tzinfo is not None and begin < valid_until:
            keys = ("tariff_mode", "currency", "import_tariff", "export_tariff", "tou_periods",
                    "tariff_timezone", "user_valid_from")
            history.append({key: previous[key] for key in keys if key in previous} |
                           {"effective_from": start, "valid_until": valid_until.isoformat()})
    return history



def forecast_grid_outlook(forecast, now, rates):
    """Value only the remaining, existing V2 hourly import/export projection."""
    indexed = {}
    ready = forecast.get("status") == "Ready" and forecast.get("forecast_engine_mode") == "v2"
    if ready:
        for time, solar, house, imported, exported in forecast.get("finance_hours", ()):
            try:
                stamp = datetime.fromisoformat(time)
            except (TypeError, ValueError):
                continue
            if stamp.tzinfo is None:
                continue
            stamp = stamp.astimezone(timezone.utc)
            if stamp.minute or stamp.second or stamp.microsecond:
                continue
            inputs = tuple(energy_value(value) for value in (solar, house, imported, exported))
            indexed[stamp] = inputs if stamp not in indexed else (None,) * 4

    today = dt_util.as_local(now).date()
    start_hour = now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    if start_hour < now:
        start_hour += timedelta(hours=1)
    result = {}
    for offset in range(7):
        day = today + timedelta(days=offset)
        start = max(start_hour, dt_util.as_utc(dt_util.start_of_local_day(day)))
        finish = dt_util.as_utc(dt_util.start_of_local_day(day + timedelta(days=1)))
        expected = max(0, (finish - start) // timedelta(hours=1))
        amounts = []
        energy_hours = 0
        for hour in range(expected):
            stamp = start + timedelta(hours=hour)
            solar, house, imp, exp = indexed.get(stamp, (None,) * 4)
            if None in (solar, house, imp, exp):
                continue
            energy_hours += 1
            buy, sell = rates(stamp)
            if (imp == 0 or buy is not None) and (exp == 0 or sell is not None):
                amounts.append((imp * buy if imp else 0) - (exp * sell if exp else 0))
        covered = round(sum(amounts) / 1000, 4) if amounts else None
        complete = expected > 0 and len(amounts) == expected
        result[day.isoformat()] = {
            "estimated_net_grid_expenditure": covered if complete else None,
            "covered_estimated_net_grid_expenditure": covered,
            "expected_hours": expected, "priced_hours": len(amounts),
            "reason": ("No full forecast hours remain" if not expected else
                       "Qualified V2 hourly energy forecast unavailable" if not energy_hours else
                       "Matching prospective tariff unavailable" if not amounts else
                       "Estimated grid energy balance" if complete else "Partial forecast or price coverage"),
        }
    return result


def hourly_meter_finance_rows(statistics, groups, start, end, timestamp, audit=None, *, include_precision=False):
    """Require adjacent hourly counter readings from every mapped meter in a channel."""
    changes = {}
    hour = timedelta(hours=1)
    first = start.replace(minute=0, second=0, microsecond=0)
    if first < start:
        first += hour
    expected = max(0, (end - first) // hour)
    for entity_id in {entity for group in groups.values() for entity in group}:
        readings, duplicates = {}, set()
        off_hour_rows = invalid_timestamp_rows = 0
        for row in statistics.get(entity_id) or ():
            if not isinstance(row, dict):
                invalid_timestamp_rows += 1
                continue
            stamp = timestamp(row.get("start"))
            if stamp is None or stamp.tzinfo is None:
                invalid_timestamp_rows += 1
                continue
            stamp = stamp.astimezone(timezone.utc)
            if stamp.minute or stamp.second or stamp.microsecond:
                off_hour_rows += 1
                continue
            if stamp in readings:
                duplicates.add(stamp)
            readings[stamp] = finite_number(row.get("sum"))

        outcomes, deltas = Counter(), {}
        precision = {}
        for index in range(expected):
            stamp = first + index * hour
            previous = stamp - hour
            value, prior = readings.get(stamp), readings.get(previous)
            if stamp in duplicates or previous in duplicates:
                outcomes["duplicate_counter_bucket"] += 1
            elif stamp not in readings:
                outcomes["current_bucket_missing"] += 1
            elif previous not in readings:
                outcomes["adjacent_baseline_missing"] += 1
            elif value is None or prior is None:
                outcomes["counter_value_invalid"] += 1
            elif value < prior:
                outcomes["counter_decrease"] += 1
            else:
                deltas[stamp] = value - prior
                if include_precision:
                    precision[stamp] = ulp(value) + ulp(prior) + ulp(deltas[stamp])
        changes[entity_id] = (deltas, precision)
        if audit is not None:
            audit.setdefault("meters", {})[entity_id] = {
                **dict(sorted(outcomes.items())), "accepted_hours": len(deltas),
                "off_hour_rows": off_hour_rows, "invalid_timestamp_rows": invalid_timestamp_rows,
            }
    output = {}
    for channel, ids in groups.items():
        complete = set.intersection(*(set(changes[entity][0]) for entity in ids)) if ids else set()
        if audit is not None:
            audit.setdefault("channels", {})[channel] = {
                "mapped_meters": list(ids), "accepted_hours": len(complete),
                "incomplete_hours": expected - len(complete),
            }
        for stamp in complete:
            target = output.setdefault(stamp, {"start": stamp.isoformat()})
            target[channel] = sum(changes[entity][0][stamp] for entity in ids)
            if include_precision:
                target["_arithmetic_uncertainty_kwh"] = (
                    target.get("_arithmetic_uncertainty_kwh", 0.0)
                    + sum(changes[entity][1][stamp] for entity in ids)
                    + len(ids) * ulp(target[channel])
                )
    if audit is not None:
        audit.update(start=start.isoformat(), end=end.isoformat(), expected_hours=expected, requested_unit="kWh")
    return [output[key] for key in sorted(output)]
