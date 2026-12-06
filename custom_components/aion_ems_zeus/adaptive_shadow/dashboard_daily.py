"""Detached provider outlook and authenticated completed-day accuracy."""
from datetime import date, timedelta
from contextlib import closing
from statistics import mean
from .engine import valid, stamp


def provider_outlook(rows, today):
    """Preserve provider solar values; never extrapolate rolling correction."""
    if type(today) is not date or not isinstance(rows, list) or len(rows) != 7:
        return None
    result = []
    for i, row in enumerate(rows):
        day = (today + timedelta(days=i)).isoformat()
        if not isinstance(row, dict) or row.get('date') != day or not valid(row.get('expected_solar_kwh')):
            return None
        result.append(dict(date=day, expected_solar_kwh=row['expected_solar_kwh']))
    return result


def daily_quality(pipeline, now, *, fingerprint=None):
    """Read authenticated state and actual issued calendar captures under guard.

    Use native planning accuracy formula; never score the unramped candidate.
    Only current configuration and retained completed days are considered.
    """
    try:
        with pipeline.guard() as (p, c):
            if fingerprint is not None and c.key != fingerprint:
                raise ValueError('configuration mismatch')
            today = stamp(now).astimezone(c.zone).date()
            with closing(p.connect(c)) as db, db:
                p.setup(db)
                result = daily_quality_in_transaction(p, c, db, now)
                p.pin(c)
        return result
    except Exception:
        return None
    return None


def daily_quality_in_transaction(p, c, db, now):
    today = stamp(now).astimezone(c.zone).date()
    state = p.load(db, c)
    if state.clock is not None and state.clock > stamp(now):
        raise ValueError('future state')
    pairs = []
    boundary = p.recovery_boundary(db,c) if hasattr(p, "recovery_boundary") else None
    for day, row in sorted(state.engine.rows.items()):
        if date.fromisoformat(day) >= today or row.get('eligible') is not True or row.get('historical') is not False:
            continue
        raw = db.execute('SELECT data FROM captures WHERE fingerprint=? AND day=?', (c.key, day)).fetchone()
        if raw is None:
            continue
        capture = p.open(c, raw[0])
        if boundary is not None and stamp(capture["start"]) <= boundary:
            continue
        actual, baseline, issued = row['actual'], row['baseline'], capture['calendar_candidate_kwh']
        if capture['configuration'] != c.key or not all(valid(x) for x in (actual, baseline, issued)):
            raise ValueError('invalid daily evidence')
        if baseline == 0 or issued == 0:
            continue
        def accuracy(prediction):
            return round(100 * (1 - abs(actual-prediction)/max(actual,prediction,0.001)), 1)
        pairs.append((accuracy(baseline), accuracy(issued)))
    if pairs:
        return dict(completed_days=len(pairs), baseline_accuracy_percent=mean(x[0] for x in pairs), adaptive_accuracy_percent=mean(x[1] for x in pairs))
    return None
