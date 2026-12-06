"""Diagnostic forecast regimes; no training or production consumers."""
from collections import Counter
from datetime import datetime, timedelta, timezone
from math import isfinite, sin, radians
from zoneinfo import ZoneInfo
from .v3_shadow_geometry import solar_position


def number(value, maximum):
    return value if type(value) in (int, float) and isfinite(value) and 0 <= value <= maximum else None


def classify(row, elevation, radiation_known):
    if elevation <= 0:
        return 'night'
    if elevation < 5:
        return 'twilight'
    condition = str(row.get('condition', '')).lower()
    if condition in ('snowy', 'snowy-rainy', 'hail', 'rainy', 'pouring', 'lightning-rainy') or (number(row.get('precipitation'), 1000) or 0) > 0:
        return 'precipitation'
    if condition == 'fog':
        return 'fog_reported'
    ghi = number(row.get('global_radiation'), 2000) if radiation_known else None
    dhi = number(row.get('diffuse_radiation'), 2000) if radiation_known else None
    cloud = number(row.get('cloud_coverage'), 100)
    # Extraterrestrial horizontal proxy, NOT a calibrated clear-sky model.
    ratio = ghi / (1361 * sin(radians(elevation))) if ghi is not None else None
    if ratio is not None and ratio > 1.2:
        return 'unknown'
    if ratio is not None and ratio <= .35 and dhi is not None and ghi > 0 and .8 <= dhi / ghi <= 1:
        return 'overcast'
    if cloud is not None:
        if cloud >= 85 and (ratio is None or ratio <= .55):
            return 'overcast'
        if cloud <= 20 and (ratio is None or ratio >= .55):
            return 'clear_sky'
        if 20 < cloud < 85:
            return 'partly_cloudy'
        return 'unknown'
    if ratio is not None:
        if ratio >= .65:
            return 'clear_sky'
        if ratio <= .25:
            return 'overcast'
        return 'partly_cloudy'
    return {'sunny':'clear_sky','partlycloudy':'partly_cloudy','cloudy':'overcast'}.get(condition,'unknown')


def summarize(captures, latitude, longitude, local_timezone, target_date):
    latest = {}
    for capture in captures:
        source = capture.get('source')
        if source and capture.get('retrieved_at_utc') and (source not in latest or capture['retrieved_at_utc'] > latest[source]['retrieved_at_utc']):
            latest[source] = capture
    result = dict(status='diagnostic_only', mode='read_only_shadow', learning_enabled=False, production_applied=False, control_permission=False, accuracy_validated=False, target_date=target_date, sources=[])
    try:
        zone = ZoneInfo(local_timezone)
        solar_position(datetime.now(timezone.utc), latitude, longitude)
    except (ValueError, TypeError, KeyError):
        result['status']='invalid_geometry_or_timezone'; return result
    for source, capture in sorted(latest.items())[:12]:
        counts = Counter(); seen=set()
        radiation_known = source == 'open_meteo_direct_api' or capture.get('source_name') == 'Opendata Weather'
        for row in capture.get('rows', []):
            try:
                end = datetime.fromisoformat(row['target_utc'])
                if end.utcoffset() is None: continue
                end=end.astimezone(timezone.utc)
                midpoint=end-timedelta(minutes=30) if radiation_known else end
                if midpoint.astimezone(zone).date().isoformat()!=target_date or end in seen: continue
                seen.add(end)
                elevation=solar_position(midpoint,latitude,longitude)['elevation_deg']
            except (ValueError, TypeError, KeyError): continue
            counts[classify(row,elevation,radiation_known)]+=1
        daylight=sum(v for k,v in counts.items() if k not in ('night','twilight'))
        known={k:v for k,v in counts.items() if k not in ('night','twilight','unknown')}
        dominant='unknown'
        if daylight>=3 and sum(known.values()) >= .75*daylight:
            k,v=max(known.items(),key=lambda item:item[1]); dominant=k if v/daylight>=.7 else 'mixed_variable'
        result['sources'].append(dict(source=source,capture=capture['retrieved_at_utc'],hours=len(seen),daylight_hours=daylight,regime_counts=dict(counts),dominant_available_daylight_regime=dominant,radiation_used=radiation_known))
    return result
