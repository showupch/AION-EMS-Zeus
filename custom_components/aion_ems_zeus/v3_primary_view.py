"""Experimental adapter for HA hourly global radiation (W/m², end timestamp)."""
from datetime import datetime, timezone
from math import isfinite
from .v3_adaptive_model import secondary_components


def radiation_payload(rows, latitude, longitude):
    hourly = {k: [] for k in ("time", "shortwave_radiation", "direct_normal_irradiance", "diffuse_radiation")}
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or "global_radiation" not in row:
            continue
        value = row["global_radiation"]
        if type(value) not in (int, float) or not isfinite(value) or not 0 <= value <= 1500:
            continue
        try:
            stamp = datetime.fromisoformat(row["datetime"])
            if stamp.utcoffset() is None:
                continue
            stamp = stamp.astimezone(timezone.utc)
            if stamp.minute or stamp.second or stamp.microsecond:
                continue
        except (KeyError, ValueError, TypeError):
            continue
        if stamp in seen:
            raise ValueError("duplicate radiation hour")
        seen.add(stamp)
        try:
            ghi, dni, dhi = secondary_components(value, stamp, latitude, longitude)
        except ValueError:
            continue
        for key, val in zip(hourly, (stamp.strftime("%Y-%m-%dT%H:%M"), ghi, dni, dhi)):
            hourly[key].append(val)
    return dict(timezone="GMT", utc_offset_seconds=0, latitude=latitude, longitude=longitude, hourly=hourly)


def select_daily_view(primary, fallback, day, zone, arrays):
    """Require complete local-day coverage; never mix sources within a day."""
    from .v3_shadow_arrays import array_day
    for payload, used_fallback in ((primary, False), (fallback, True)):
        if payload is None:
            continue
        try:
            return array_day(payload, day, zone, arrays), used_fallback
        except (ValueError, TypeError, KeyError, OverflowError):
            continue
    return None, False
