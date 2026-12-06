"""Read-only inventory; counts are not training eligibility or accuracy."""
from datetime import datetime, timedelta
from math import isfinite


def stamp(value):
    try:
        d = datetime.fromisoformat(value)
        return d if d.utcoffset() is not None else None
    except (ValueError, TypeError):
        return None


def inventory(captures, actual, dc_hours):
    sources = {}
    for c in captures:
        source = c.get('source')
        if not source:
            continue
        s = sources.setdefault(source, dict(source=source, captures=0, rows=0, radiation_rows=0, strictly_forward_radiation_rows=0, unique_forward_radiation_hours=0, _hours=set()))
        s['captures'] += 1
        retrieved = stamp(c.get('retrieved_at_utc'))
        for row in c.get('rows', []):
            s['rows'] += 1
            value = row.get('global_radiation')
            if type(value) not in (int, float) or not isfinite(value) or value < 0:
                continue
            s['radiation_rows'] += 1
            target = stamp(row.get('target_utc'))
            # Conservative one-hour lead for preceding-hour means.
            if retrieved and target and retrieved < target - timedelta(hours=1):
                s['strictly_forward_radiation_rows'] += 1
                s['_hours'].add(target)
    for s in sources.values():
        s['unique_forward_radiation_hours'] = len(s.pop('_hours'))
    actual = actual or {}
    return dict(status='inventory_only', mode='read_only_shadow', learning_enabled=False,
                accuracy_validated=False, provider_issue_time_verified=False,
                authoritative_actual_days=actual.get('authoritative_actual_days'),
                compared_days=actual.get('compared_days'), paired_days=actual.get('paired_days'),
                actuals_without_eligible_forecast=actual.get('authoritative_actuals_without_eligible_forecast'),
                dc_archive_records=len(dc_hours), sources=sorted(sources.values(), key=lambda s:s['source'])[:12],
                note='Forward radiation counts use retrieval before interval start; revisions are not independent samples. No training eligibility inferred.')
