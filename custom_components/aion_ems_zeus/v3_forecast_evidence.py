"""Read-only forecast evidence; no calibration or control decisions."""
import math
from datetime import datetime


def valid(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def latest_comparison(rows, actuals):
    """Keep all values from one frozen capture; never mix revisions or dates."""
    eligible = []
    for row in rows:
        actual = actuals.get(row.get('date'))
        if isinstance(actual, dict):
            actual = actual.get('kwh')
        if not valid(actual) or not valid(row.get('candidate_kwh')):
            continue
        try:
            stamp = datetime.fromisoformat(row['capture'])
            if stamp.utcoffset() is None:
                continue
        except (KeyError, ValueError, TypeError):
            continue
        eligible.append((stamp, row, actual))
    if not eligible:
        return None
    _, row, actual = max(eligible, key=lambda item: (item[1]['date'], item[0]))
    result = {k: row.get(k) for k in ('date', 'capture', 'model_revision', 'candidate_kwh', 'v2', 'v3', 'provider_a_kwh', 'provider_b_kwh', 'issue_time_verified')}
    result['actual_kwh'] = actual
    result['errors_kwh'] = {k: round(row[k]-actual, 4) for k in ('candidate_kwh', 'v2', 'v3', 'provider_a_kwh', 'provider_b_kwh') if valid(row.get(k))}
    return result


def provider_spread(row):
    """Scenario span, not a calibrated confidence interval."""
    a, b = row.get('provider_a_kwh'), row.get('provider_b_kwh')
    if not valid(a) or not valid(b):
        return {}
    return {'provider_low_kwh': min(a,b), 'provider_high_kwh': max(a,b),
            'provider_span_kind': 'unvalidated_provider_scenarios',
            'informational_reference_kwh': row.get('v2') if valid(row.get('v2')) else None,
            'informational_reference_model': 'protected_v2'}
