"""Optional metered gas accounting; deliberately independent of electricity."""
from datetime import date, datetime, time, timedelta, timezone
from math import isfinite
import re

UNITS = {"m³": "m³", "m3": "m³", "Wh": "Wh", "kWh": "kWh", "MWh": "MWh"}
HOUR = timedelta(hours=1)


def number(value):
    try:
        n = float(value)
        return n if not isinstance(value, bool) and isfinite(n) and n >= 0 else None
    except (ValueError, TypeError, OverflowError):
        return None


def update_profile(old, data, attrs, today, electrical_ids=()):
    if not data.get("enabled"):
        return {**old, "enabled": False}
    meter = str(data.get("meter", "")).strip()
    unit = UNITS.get(attrs.get("unit_of_measurement"))
    if not re.fullmatch(r"sensor\.[a-z0-9_]+", meter) or meter in electrical_ids or meter.startswith("sensor.aion_ems_zeus_"):
        raise ValueError("Select a separate cumulative gas meter, not an electricity meter.")
    if not unit or attrs.get("state_class") not in ("total", "total_increasing"):
        raise ValueError("Gas meter must have total or total_increasing state class and m³, Wh, kWh or MWh units.")
    if old.get("meter") and (old["meter"] != meter or old.get("unit") != unit):
        raise ValueError("Changing a configured gas meter or its unit requires a separate migration to preserve accounting history.")
    boiler = str(data.get("boiler", "")).strip()
    if boiler and not re.fullmatch(r"(sensor|binary_sensor|climate|switch)\.[a-z0-9_]+", boiler):
        raise ValueError("Invalid read-only boiler status entity.")
    rates = list(old.get("rates") or [])
    if data.get("save_rate"):
        day = date.fromisoformat(str(data.get("effective_date") or today.isoformat())).isoformat()
        basis = data.get("basis")
        if basis not in ("kWh", "m³"):
            raise ValueError("Choose the unit billed by your supplier.")
        if unit != "m³" and basis == "m³":
            raise ValueError("A kWh meter cannot be billed in m³ without separately measured volume.")
        factor = number(data.get("factor"))
        if data.get("factor") not in (None, "") and (factor is None or factor <= 0):
            raise ValueError("Enter a positive supplier conversion factor in kWh/m³.")
        price = number(data.get("price"))
        if data.get("price") not in (None, "") and price is None:
            raise ValueError("Gas rate must be a finite non-negative amount.")
        currency = str(data.get("currency") or "").upper()
        if not re.fullmatch(r"[A-Z]{3}", currency):
            raise ValueError("Currency must be a three-letter code.")
        if any(r.get("date") == day for r in rates) and not data.get("confirm_replace"):
            raise ValueError("Confirm replacement of the saved gas tariff for this date.")
        rates = [r for r in rates if r.get("date") != day]
        rates.append({"date": day, "basis": basis, "factor": factor, "price": price, "currency": currency})
        rates.sort(key=lambda r: r["date"])
        if len(rates) > 366:
            raise ValueError("Maximum 366 dated gas rate records.")
    return {"enabled": True, "meter": meter, "unit": unit, "boiler": boiler, "rates": rates}


def validate_test_profile_removal(profile, confirmed):
    """Permit removal only of the reserved, disabled simulation profile."""
    if confirmed is not True:
        raise ValueError("Explicit confirmation is required to remove the test gas profile.")
    if profile.get("enabled") is not False:
        raise ValueError("Disable gas support before removing the test profile.")
    if profile.get("meter") != "sensor.zeus_test_gas_meter" or profile.get("unit") != "m³" or profile.get("boiler"):
        raise ValueError("Only the reserved Zeus Test Gas Meter profile can be removed by this action.")


def selected_window(period, selected, now, accounting_year_start, epoch=None):
    """A selected local day anchors one full calendar/billing period, capped at now."""
    if selected > now.date():
        raise ValueError("Future gas statistics are unavailable.")
    if period == "today":
        first, stop = selected, selected + timedelta(days=1)
    elif period == "week":
        first = selected - timedelta(days=selected.weekday())
        stop = first + timedelta(days=7)
    elif period == "month":
        first = selected.replace(day=1)
        stop = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    elif period == "year":
        first = accounting_year_start(selected)
        stop = accounting_year_start(first + timedelta(days=367))
    else:
        raise ValueError("Unsupported gas statistics period.")
    start = datetime.combine(first, time.min, tzinfo=now.tzinfo)
    end = min(datetime.combine(stop, time.min, tzinfo=now.tzinfo), now)
    # Preserve the accounting epoch. An entirely older range has no evidence.
    if epoch is not None:
        start = min(max(start, epoch), end)
    return start, end, first, stop


def bounds(start, end):
    end = end.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    start = start.astimezone(timezone.utc)
    rounded = start.replace(minute=0, second=0, microsecond=0)
    return max(rounded + (HOUR if rounded != start else timedelta()), end - timedelta(days=366)), end


def aggregate(profile, rows, start, end, zone, period):
    """Sum only qualified non-negative Recorder hourly changes; missing is not zero."""
    start, end = bounds(start, end)
    expected = max(0, int((end - start) / HOUR))
    changes = {}
    for row in rows:
        try:
            raw = row["start"]
            stamp = datetime.fromtimestamp(raw, timezone.utc) if isinstance(raw, (float, int)) else datetime.fromisoformat(raw).astimezone(timezone.utc)
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            continue
        if start <= stamp < end and not (stamp.minute or stamp.second or stamp.microsecond):
            # A duplicate interval is ambiguous, rather than double counted.
            changes[stamp] = number(row.get("change")) if stamp not in changes else None
    rates = sorted(profile.get("rates", []), key=lambda r: r["date"])
    sums = {"volume": 0.0, "energy": 0.0, "cost": 0.0}
    counts = {k: 0 for k in sums}
    currencies = set()
    buckets = {}
    observed = 0
    rate = None
    i = 0
    for h in range(expected):
        stamp = start + h * HOUR
        local = stamp.astimezone(zone)
        day = local.date().isoformat()
        while i < len(rates) and rates[i]["date"] <= day:
            rate = rates[i]
            i += 1
        interval_rate = rate
        end_day = (stamp + HOUR - timedelta(microseconds=1)).astimezone(zone).date().isoformat()
        if i < len(rates) and rates[i]["date"] <= end_day:
            # The aggregate crosses a tariff boundary, and its sub-hour consumption
            # is not known. Keep metered volume/native energy, not a guessed charge.
            interval_rate = None
        label = local.isoformat(timespec="minutes") if period == "today" else ((local.date() - timedelta(days=local.weekday())).isoformat() if period == "year" else day)
        b = buckets.setdefault(label, {"label": label, "expected": 0, "observed": 0, "volume": None, "energy": None, "volume_hours": 0, "energy_hours": 0})
        b["expected"] += 1
        amount = changes.get(stamp)
        if amount is None:
            continue
        b["observed"] += 1
        observed += 1
        volume = amount if profile["unit"] == "m³" else None
        factor = number(interval_rate.get("factor")) if interval_rate else None
        energy = (volume * factor if factor is not None and factor > 0 else None) if volume is not None else amount * {"Wh": .001, "kWh": 1, "MWh": 1000}[profile["unit"]]
        charge = None
        if interval_rate and number(interval_rate.get("price")) is not None:
            base = volume if interval_rate["basis"] == "m³" else energy
            if base is not None:
                charge = base * interval_rate["price"]
                currencies.add(interval_rate["currency"])
        for k, value in (("volume", volume), ("energy", energy), ("cost", charge)):
            if value is not None and isfinite(value):
                sums[k] += value
                counts[k] += 1
                if k != "cost":
                    b[k] = (b[k] or 0) + value
                    b[f"{k}_hours"] += 1
    currency = next(iter(currencies)) if len(currencies) == 1 else None
    result = {k: round(sums[k], 6) if counts[k] and (k != "cost" or currency) and isfinite(sums[k]) else None for k in sums}
    return {**result, "currency": currency, "expected": expected, "observed": observed,
            "counts": counts, "cost_complete": bool(expected and counts["cost"] == expected and currency and result["cost"] is not None),
            "start": start.isoformat(), "end": end.isoformat(), "rows": list(buckets.values()),
            "unit": profile["unit"], "period": period}
