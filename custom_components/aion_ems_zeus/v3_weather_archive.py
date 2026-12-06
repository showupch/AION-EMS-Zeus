"""Bounded, read-only archive of original provider hourly forecast acquisitions."""
from datetime import datetime, timezone, timedelta
import math

RETENTION_DAYS = 90
MAX_CAPTURES = 1200
MAX_ROWS = 336
FIELDS = ('global_radiation', 'direct_normal_irradiance', 'diffuse_radiation', 'sunshine_minutes', 'temperature', 'wind_speed', 'precipitation', 'precipitation_probability', 'cloud_coverage', 'condition')

def utc_stamp(value):
    try:
        dt = datetime.fromisoformat(value)
        return dt.astimezone(timezone.utc).isoformat() if dt.tzinfo is not None else None
    except (TypeError, ValueError):
        return None

def capture_weather(source, name, retrieved, rows, units=None):
    stamp = utc_stamp(retrieved)
    if not stamp or not source:
        return None
    valid = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        target = utc_stamp(row.get('datetime'))
        if not target:
            continue
        item = {'target_utc': target}
        for key in FIELDS:
            value = row.get(key)
            if isinstance(value, str) or (type(value) in (int, float) and math.isfinite(value)):
                item[key] = value
        valid.setdefault(target, item)
    if not valid:
        return None
    return {'source': source, 'source_name': name, 'retrieved_at_utc': stamp,
            'issue_time_verified': False, 'units': units or {},
            'rows': [valid[k] for k in sorted(valid)[:MAX_ROWS]]}

def retain_weather(existing, capture, now):
    cutoff = (now.astimezone(timezone.utc) - timedelta(days=RETENTION_DAYS)).isoformat()
    records = {}
    for item in [*existing, capture]:
        if not isinstance(item, dict):
            continue
        stamp = utc_stamp(item.get('retrieved_at_utc'))
        if stamp and stamp >= cutoff and item.get('source') and isinstance(item.get('rows'), list):
            records.setdefault((stamp, item['source']), item)
    return [records[k] for k in sorted(records)[-MAX_CAPTURES:]]
