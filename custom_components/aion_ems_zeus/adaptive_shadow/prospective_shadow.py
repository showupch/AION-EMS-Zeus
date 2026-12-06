"""Prospective evaluation of immutable, pre-cutoff provisional shadow forecasts."""

from datetime import timedelta
from math import fsum

from .ha_recorder import utc

REQUIRED_DAYS = 7
DETERIORATION_DAYS = 3
EVALUATION_RETENTION = timedelta(days=90)
CANDIDATE_LIFETIME = timedelta(minutes=30)
POLICY = 'provisional_daily_v1'


def setup(db):
    db.execute('CREATE TABLE IF NOT EXISTS prospective_trial ('
               'day TEXT PRIMARY KEY, issued TEXT NOT NULL, generated TEXT NOT NULL, '
               'inputs_observed TEXT NOT NULL, expires TEXT NOT NULL, policy TEXT NOT NULL, '
               'v2 REAL NOT NULL, trial REAL NOT NULL, first_actual REAL, first_observed TEXT, '
               'latest_actual REAL, latest_observed TEXT, revisions INTEGER NOT NULL DEFAULT 0)')


def freeze_trial(db, config, target, observed, generated, fetched, candidate):
    """Persist only an actual live, pre-cutoff decision with already observed inputs."""
    cutoff = utc(config.cutoff(target))
    expires = min(observed + CANDIDATE_LIFETIME, fetched + CANDIDATE_LIFETIME,
                  generated + CANDIDATE_LIFETIME, cutoff)
    tomorrow = observed.astimezone(config.zone).date() + timedelta(days=1)
    if target != tomorrow or not (fetched <= observed < expires and generated <= observed):
        return None
    db.execute('INSERT OR IGNORE INTO prospective_trial '
               '(day, issued, generated, inputs_observed, expires, policy, v2, trial) '
               'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
               (target.isoformat(), observed.isoformat(), generated.isoformat(),
                fetched.isoformat(), expires.isoformat(), POLICY, candidate['v2_kwh'], candidate['shadow_kwh']))
    return expires.isoformat()


def update_outcomes(db, days, readings, observed):
    """Re-score fixed pairs. Only a successfully re-read range can retract outcomes."""
    start, end = days[0].isoformat(), days[-1].isoformat()
    for day, first, latest, previous_observed in db.execute(
        'SELECT day, first_actual, latest_actual, latest_observed FROM prospective_trial '
        'WHERE day BETWEEN ? AND ? AND policy=?', (start, end, POLICY)
    ).fetchall():
        value = readings.get(day)
        if previous_observed is not None and utc(previous_observed) > observed:
            raise ValueError('prospective outcome clock regression')
        if value is None and first is None:
            continue
        stamp = observed.isoformat()
        db.execute('UPDATE prospective_trial SET first_actual=COALESCE(first_actual, ?), '
                   'first_observed=COALESCE(first_observed, ?), latest_actual=?, latest_observed=?, '
                   'revisions=revisions+? WHERE day=?',
                   (value, stamp, value, stamp, int(first is not None and value != latest), day))


def errors(pairs):
    if not pairs:
        return None, None
    return (fsum(abs(baseline - actual) for baseline, _, actual in pairs) / len(pairs),
            fsum(abs(candidate - actual) for _, candidate, actual in pairs) / len(pairs))


def diagnostics(db, days, paired_days, fresh):
    """Describe readiness without selecting or activating an official forecast."""
    start, end = days[0].isoformat(), days[-1].isoformat()
    rows = db.execute('SELECT day, v2, trial, first_actual, latest_actual, revisions '
                      'FROM prospective_trial WHERE day BETWEEN ? AND ? AND policy=? ORDER BY day',
                      (start, end, POLICY)).fetchall()
    latest = {day: (v2, trial, actual) for day, v2, trial, _, actual, _ in rows if actual is not None}
    first = [(v2, trial, actual) for _, v2, trial, actual, _, _ in rows if actual is not None]
    wins = sum(abs(trial - actual) < abs(v2 - actual) for v2, trial, actual in latest.values())
    recent = [latest[day.isoformat()] for day in days[-REQUIRED_DAYS:] if day.isoformat() in latest]
    tail = [latest[day.isoformat()] for day in days[-DETERIORATION_DAYS:] if day.isoformat() in latest]
    v2_mae, trial_mae = errors(latest.values())
    first_v2_mae, first_trial_mae = errors(first)
    recent_v2, recent_trial = errors(recent)
    tail_v2, tail_trial = errors(tail)
    deteriorating = (len(tail) == DETERIORATION_DAYS and tail_trial > 1.1 * tail_v2
                     and tail_trial - tail_v2 >= .05)
    if not fresh:
        status = 'recorder_unavailable'
    elif deteriorating:
        status = 'deteriorating'
    elif len(recent) < REQUIRED_DAYS:
        status = 'prospective_warmup'
    elif recent_v2 <= 0 or recent_trial > .9 * recent_v2:
        status = 'no_prospective_advantage'
    else:
        status = 'ready_for_review'
    return dict(policy=POLICY, status=status, prospective_scored_days=len(latest),
                consecutive_window_days_scored=len(recent), required_prospective_days=REQUIRED_DAYS,
                paired_training_window_days=paired_days, prospective_wins=wins,
                provisional_v2_mae_kwh=v2_mae, provisional_trial_mae_kwh=trial_mae,
                first_observed_v2_mae_kwh=first_v2_mae, first_observed_trial_mae_kwh=first_trial_mae,
                recent_v2_mae_kwh=recent_v2, recent_trial_mae_kwh=recent_trial,
                revisions=sum(row[5] for row in rows),
                evaluated_through=end, operating_forecast='v2')


def diagnostic_at(result, observed):
    """Expire a detached diagnostic even when no further coordinator update runs."""
    if result is None or result.get('status') != 'shadow_ready':
        return result
    now = utc(observed)
    if utc(result['observed_at']) <= now < utc(result['valid_until']):
        return result
    from .provisional_shadow import fallback
    expired = fallback('candidate_expired', result['v2_kwh'])
    if 'selection_readiness' in result:
        expired['selection_readiness'] = dict(result['selection_readiness'], candidate_available=False,
                                              candidate_ready_for_review=False)
    return expired
