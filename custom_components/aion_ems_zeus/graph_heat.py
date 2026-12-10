"""Read-only historical period projection for the experimental Heat Pump charts."""
from bisect import bisect_right
from datetime import datetime, time, timedelta, timezone
from math import fsum

from homeassistant.util import dt as dt_util

from .measurement_evidence import energy_value, finite_number

HOUR = timedelta(hours=1)


def period_buckets(start, end, period, zone):
    """Use closed UTC hours, grouped by civil day or ISO week."""
    start = start.astimezone(timezone.utc)
    end = end.astimezone(timezone.utc)
    cursor = start.replace(minute=0, second=0, microsecond=0)
    if cursor < start:
        cursor += HOUR
    finish = end.replace(minute=0, second=0, microsecond=0)
    groups = {}
    while cursor < finish:
        local = cursor.astimezone(zone)
        day = local.date()
        key = day - timedelta(days=day.weekday()) if period == "year" else day
        groups.setdefault(key, []).append(cursor)
        cursor += HOUR
    return list(groups.values())


def normalized_statistics(rows, field):
    """Ignore malformed or duplicated buckets rather than favoring one revision."""
    indexed = {}
    for row in rows:
        try:
            raw = row["start"]
            stamp = datetime.fromtimestamp(raw, timezone.utc) if isinstance(raw, (int, float)) else dt_util.parse_datetime(raw)
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            continue
        if stamp is None or stamp.tzinfo is None or stamp.minute or stamp.second or stamp.microsecond:
            continue
        convert = energy_value if field == "change" else finite_number
        indexed[stamp] = None if stamp in indexed else convert(row.get(field))
    return indexed


def binary_intervals(rows):
    states = {}
    for row in rows:
        if row.last_changed is not None:
            states[row.last_changed] = {"on": 1, "off": 0}.get(row.state)
    stamps = sorted(states)
    return stamps, [states[stamp] for stamp in stamps]


def runtime_minutes(stream, start, end):
    stamps, states = stream
    index = bisect_right(stamps, start) - 1
    if index < 0:
        return None
    runtime, cursor = 0.0, start
    while cursor < end:
        boundary = min(end, stamps[index + 1]) if index + 1 < len(stamps) else end
        state = states[index]
        if state is None:
            return None
        runtime += (boundary - cursor).total_seconds() / 60 if state else 0
        cursor = boundary
        index += 1
    return round(runtime, 2)


def aggregate_heat(statistics, mappings, raw_binary, groups, zone):
    keys = {"power": "change", "thermal": "change", "speed": "mean", "outside": "mean"}
    series = {key: [] for key in (*keys, "cop")}
    indexed = {key: normalized_statistics(statistics.get(mappings.get(key), []), field)
               for key, field in keys.items()}
    binaries = {key: binary_intervals(raw_binary.get(mappings.get(key), []))
                for key in ("heating", "compressor")}
    activity = []
    for hours in groups:
        start, end = hours[0], hours[-1] + HOUR
        at = start.astimezone(zone).isoformat()
        # An incomplete series remains unavailable. Mean speed and temperature
        # represent equal-duration Recorder hours, not raw change-count averages.
        totals = {}
        for key, points in indexed.items():
            values = [points.get(hour) for hour in hours]
            totals[key] = fsum(values) if None not in values else None
            value = totals[key]
            scale = 1000 if keys[key] == "change" else 1
            series[key].append({"at": at, "value": value * scale / len(hours) if value is not None else None})
        electric, thermal = totals["power"], totals["thermal"]
        cop = thermal / electric if electric is not None and electric > 0 and thermal is not None else None
        series["cop"].append({"at": at, "value": cop})
        activity.append({"at": at, **{key: runtime_minutes(stream, start, end) for key, stream in binaries.items()}})
    return {"series": series, "activity": activity}
