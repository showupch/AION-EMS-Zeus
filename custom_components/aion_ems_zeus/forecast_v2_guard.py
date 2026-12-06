"""Explicit condition fallback and verified V2 archive reference."""
from datetime import datetime, timedelta
import math
from .v3_shadow_actual_audit import valid_forecast


def condition_fallback(factor, matched, condition):
    if not matched or not condition or isinstance(factor, bool):
        return None
    try:
        value = float(factor)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and 0 <= value <= 1 else None


def inspect_v2_reference(summary, target, received):
    diagnostic = {'forecast_status': summary.get('status'), 'engine_mode': summary.get('forecast_engine_mode'), 'target_date': target, 'generated_at': summary.get('rolling_horizon_started_at')}
    def reject(reason):
        return None, dict(diagnostic, reason=reason)
    if summary.get('status') != 'Ready':
        return reject('forecast_not_ready')
    if summary.get('forecast_engine_mode') != 'v2':
        return reject('engine_not_v2')
    try:
        generated = datetime.fromisoformat(summary['rolling_horizon_started_at'])
        age = received - generated
        diagnostic['age_seconds'] = age.total_seconds()
        if not timedelta(0) <= age <= timedelta(minutes=30):
            return reject('forecast_stale_or_future')
    except (KeyError, TypeError, ValueError, OverflowError):
        return reject('invalid_generation_timestamp')
    for row in summary.get('daily_forecast') or []:
        if not isinstance(row, dict) or row.get('date') != target or row.get('label') != 'Tomorrow':
            continue
        candidate = (row.get('solar_forecast_diagnostics') or {}).get('forecast_correction_candidate') or {}
        value = candidate.get('candidate_kwh')
        diagnostic.update(candidate_source=candidate.get('candidate_source'), candidate_mode=candidate.get('active_engine_mode'), candidate_target=candidate.get('target_date'))
        if candidate.get('active_engine_mode') != 'v2': return reject('candidate_mode_mismatch')
        if candidate.get('candidate_source') != 'active_v2_hourly': return reject('candidate_source_mismatch')
        if candidate.get('target_date') != target: return reject('candidate_target_mismatch')
        if not valid_forecast(value): return reject('invalid_candidate_energy')
        return {'forecast_v2_kwh': value, 'forecast_v2_generated_at': generated.isoformat(), 'forecast_v2_source': 'active_v2_hourly', 'forecast_v2_revision': 'condition-fallback-v1'}, dict(diagnostic, reason='verified')
    return reject('tomorrow_row_missing')


def verified_v2_reference(summary, target, received):
    return inspect_v2_reference(summary, target, received)[0]
