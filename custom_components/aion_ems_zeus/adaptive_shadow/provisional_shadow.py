"""Isolated, reversible provisional forecast experiment. No learning authority."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from math import fsum
from pathlib import Path
import sqlite3
from statistics import median

from .engine import Engine, valid
from .ha_recorder import utc
from .provisional_daily import RecorderWindowError, read_days
from .reference.forecast_v2_guard import inspect_v2_reference

TRAIN = 14
HOLDOUT = 7
LOOKBACK = TRAIN + HOLDOUT
REFRESH = timedelta(minutes=30)
RETENTION = timedelta(days=35)


class ProvisionalClockError(ValueError):
    pass


def fallback(reason, baseline=None):
    return dict(provenance='provisional_recorder', shadow_only=True, status='v2_fallback',
                reason=reason, v2_kwh=baseline, shadow_kwh=baseline, confidence=None)


def matches_published_energy(published, baseline):
    """Compare the two- and three-decimal representations of the V2 total."""
    if not valid(published) or not valid(baseline) or published != round(published, 2):
        return False
    # Independent rounding at the two precisions can choose different sides
    # of a half-cent boundary. Compare decimal values to avoid binary drift.
    return abs(Decimal(str(published)) - Decimal(str(baseline))) <= Decimal('0.005')


def project(pairs, baseline, capacity):
    if len(pairs) != LOOKBACK:
        return fallback('insufficient_contiguous_coverage', baseline)
    if (not valid(baseline) or not valid(capacity) or capacity == 0
            or any(not valid(forecast) or not valid(actual) for forecast, actual in pairs)):
        return fallback('invalid_provisional_input', baseline)
    if sum(actual > 0 for _, actual in pairs) < TRAIN:
        return fallback('insufficient_nonzero_measurements', baseline)
    residuals = [actual - forecast for forecast, actual in pairs[:TRAIN]]
    center = median(residuals)
    threshold = max(3 * median(abs(value - center) for value in residuals), capacity * .025)
    retained = [value for value in residuals if abs(value - center) <= threshold]
    if len(retained) < 10:
        return fallback('too_many_training_outliers', baseline)
    offset = .5 * median(retained)
    agreement = sum(value * offset > 0 for value in retained) / len(retained)
    if offset == 0 or agreement < .75:
        return fallback('inconsistent_bias', baseline)

    def adjust(value):
        limit = .2 * min(value, capacity)
        return value + max(-limit, min(limit, offset))

    holdout = pairs[TRAIN:]
    base_error = fsum(abs(forecast - actual) for forecast, actual in holdout)
    shadow_error = fsum(abs(adjust(forecast) - actual) for forecast, actual in holdout)
    if base_error <= 0 or shadow_error > .9 * base_error or adjust(baseline) == baseline:
        return fallback('holdout_veto', baseline)
    skill = 1 - shadow_error / base_error
    return dict(provenance='provisional_recorder', shadow_only=True, status='shadow_ready',
                v2_kwh=baseline, shadow_kwh=adjust(baseline),
                confidence=round(100 * skill * len(retained) / TRAIN, 2),
                holdout_v2_mae=base_error / HOLDOUT, holdout_shadow_mae=shadow_error / HOLDOUT,
                training_days=len(retained), holdout_days=HOLDOUT)


class ProvisionalShadow:
    """Bounded entry-local persistence. Rebuild from pairs, never from prior weights."""

    def __init__(self, path):
        self.path = Path(path)

    def evaluate(self, config, summary, observed, fetch, *, prospective=False, clock=None):
        config = Engine(config)
        observed = utc(observed)
        today = observed.astimezone(config.zone).date()
        target = today + timedelta(days=1)
        try:
            reference, diagnostic = inspect_v2_reference(summary, target.isoformat(), observed)
        except (AttributeError, TypeError, ValueError):
            reference, diagnostic = None, {'reason': 'malformed_forecast_payload'}
        if reference is None:
            return dict(fallback('unverified_v2_reference'), rejection=diagnostic['reason'])
        baseline = reference['forecast_v2_kwh']
        candidates = [row for row in (summary.get('daily_forecast') or ())
                      if isinstance(row, dict) and row.get('date') == target.isoformat()]
        captured = utc(reference['forecast_v2_generated_at'])
        if len(candidates) != 1:
            return dict(fallback('inconsistent_v2_reference'), rejection='duplicate_target_rows')
        if not valid(baseline) or baseline > 16 * config.cap:
            return dict(fallback('inconsistent_v2_reference'), rejection='baseline_outside_site_bounds')
        if not matches_published_energy(candidates[0].get('expected_solar_kwh'), baseline):
            return dict(fallback('inconsistent_v2_reference'), rejection='published_energy_mismatch')
        days = tuple(today - timedelta(days=i) for i in range(LOOKBACK + 1, 1, -1))
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS forecast (day TEXT PRIMARY KEY, value REAL NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS actual (day TEXT PRIMARY KEY, value REAL NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS scope (id INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL, '
                       'observed TEXT NOT NULL, fetched TEXT)')
            if prospective:
                from . import prospective_shadow as evaluation
                evaluation.setup(db)
                db.execute('CREATE TABLE IF NOT EXISTS collection (id INTEGER PRIMARY KEY, recorder_issue TEXT, window_end TEXT NOT NULL)')
            scope = db.execute('SELECT fingerprint, observed, fetched FROM scope WHERE id=1').fetchone()
            if scope and utc(scope[1]) > observed:
                return fallback('clock_regression', baseline)
            if scope and scope[0] != config.key:
                db.execute('DELETE FROM forecast')
                db.execute('DELETE FROM actual')
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='prospective_trial'").fetchone():
                    db.execute('DELETE FROM prospective_trial')
                if prospective:
                    db.execute('DELETE FROM collection')
                scope = None
            capture_eligible = captured <= observed <= config.cutoff(target)
            if capture_eligible:
                db.execute('INSERT OR IGNORE INTO forecast VALUES (?, ?)', (target.isoformat(), baseline))
            db.execute('DELETE FROM forecast WHERE day < ?', ((today - RETENTION).isoformat(),))
            fetched = scope[2] if scope else None
            recorder_status = db.execute('SELECT recorder_issue, window_end FROM collection WHERE id=1').fetchone() if prospective else None
            recorder_issue = recorder_status[0] if recorder_status else None
            if (fetched is None or observed - utc(fetched) >= REFRESH
                    or (recorder_status is not None and recorder_status[1] != days[-1].isoformat())
                    or utc(fetched).astimezone(config.zone).date() != today):
                fetched_ok = True
                try:
                    readings = fetch(config, days)
                    if (not isinstance(readings, dict)
                            or not readings.keys() <= {day.isoformat() for day in days}
                            or any(not valid(value) or value > 16 * config.cap for value in readings.values())):
                        raise RecorderWindowError('invalid_provisional_snapshot')
                    recorder_issue = None if readings else 'no_complete_recorder_days'
                except Exception as exc:
                    readings = {}
                    fetched_ok = False
                    recorder_issue = exc.reason if isinstance(exc, RecorderWindowError) else 'recorder_read_failed'
                if prospective:
                    db.execute('INSERT OR REPLACE INTO collection VALUES (1, ?, ?)',
                               (recorder_issue, days[-1].isoformat()))
                finished = utc(clock()) if clock is not None else observed
                if finished < observed:
                    raise ProvisionalClockError('recorder_observation_clock_regression')
                if prospective and fetched_ok:
                    evaluation.update_outcomes(db, days, readings, finished)
                # Replace the full window. Missing or revised data cannot leave
                # an older eligible value behind.
                db.execute('DELETE FROM actual')
                db.executemany('INSERT INTO actual VALUES (?, ?)', readings.items())
                fetched = finished.isoformat()
            decided = utc(clock()) if clock is not None else observed
            if decided < max(observed, utc(fetched)):
                raise ProvisionalClockError('evaluation_clock_regression')
            db.execute('INSERT OR REPLACE INTO scope VALUES (1, ?, ?, ?)',
                       (config.key, decided.isoformat(), fetched))
            rows = dict((day, (forecast, actual)) for day, forecast, actual in db.execute(
                'SELECT forecast.day, forecast.value, actual.value FROM forecast JOIN actual USING(day)'
            ))
            paired = [rows[day.isoformat()] for day in days if day.isoformat() in rows]
            if len(paired) < LOOKBACK:
                result = fallback('insufficient_contiguous_coverage', baseline)
            else:
                result = dict(project(paired, baseline, config.cap),
                              observed_at=fetched, valid_until=(utc(fetched) + REFRESH).isoformat())
            if not prospective:
                return result

            db.execute('DELETE FROM prospective_trial WHERE day < ?',
                       ((today - evaluation.EVALUATION_RETENTION).isoformat(),))
            readiness = evaluation.diagnostics(db, days, len(paired), fresh=bool(
                db.execute('SELECT 1 FROM actual LIMIT 1').fetchone()))
            readiness['required_paired_training_window_days'] = LOOKBACK
            readiness['target_day'] = target.isoformat()
            if result['status'] == 'shadow_ready':
                expires = evaluation.freeze_trial(db, config, target, decided, captured, utc(fetched), result)
                if expires is None:
                    result = fallback('outside_prospective_window', baseline)
                elif readiness['status'] in ('deteriorating', 'no_prospective_advantage'):
                    # Retain detached trial predictions so later recovery can be measured.
                    result = fallback(readiness['status'], baseline)
                else:
                    result['valid_until'] = expires

            readiness['pending_trial_days'] = db.execute(
                'SELECT COUNT(*) FROM prospective_trial WHERE day>? AND policy=?',
                (days[-1].isoformat(), evaluation.POLICY)
            ).fetchone()[0]

            readiness['candidate_available'] = result['status'] == 'shadow_ready'
            readiness['candidate_ready_for_review'] = (
                readiness['candidate_available'] and readiness['status'] == 'ready_for_review'
            )
            captured_count = db.execute('SELECT COUNT(*) FROM forecast').fetchone()[0]
            return dict(result, selection_readiness=readiness,
                        collection_status='collecting' if capture_eligible else 'waiting',
                        collection_reason=None if capture_eligible else 'past_forecast_cutoff',
                        recorder_issue=recorder_issue, captured_forecast_count=captured_count,
                        completed_at=decided.isoformat())



async def evaluate_from_recorder(hass, entry_id, config, summary, observed):
    """Use HA's Recorder worker and a separate per-entry storage namespace."""
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.statistics import get_metadata, statistics_during_period
    from .key_store import entry_root

    root = entry_root(hass.config.path('.storage', 'aion_ems_zeus_provisional_shadow'), entry_id)
    model = ProvisionalShadow(root / 'diagnostic.sqlite')

    def fetch(config, days):
        return read_days(hass, config, days, metadata=get_metadata, statistics=statistics_during_period)

    def evaluate():
        return model.evaluate(config, summary, observed, fetch, prospective=True,
                              clock=lambda: datetime.now(timezone.utc))

    return await get_instance(hass).async_add_executor_job(evaluate)
