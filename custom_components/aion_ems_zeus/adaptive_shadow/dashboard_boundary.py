"""Read-only dashboard boundary. Partial shadow projections cannot replace V2."""
from copy import deepcopy
from .engine import valid
from .dashboard_curves import validated_curve
from .dashboard_learning import learning_details
from .dashboard_daily import provider_outlook
from datetime import date

_FIELDS = ('expected_solar_next_24h_kwh', 'expected_consumption_next_24h_kwh',
           'expected_grid_import_next_24h_kwh', 'expected_grid_export_next_24h_kwh')

def dashboard_snapshot(production, shadow=None):
    """Return detached official data and separate experimental diagnostics.

    No promotion is supported until full curve, plan and quality parity exists.
    The caller supplies the current authoritative production summary.
    """
    result = dict(official=deepcopy(production), source='v2', diagnostic=None)
    if not isinstance(shadow, dict) or shadow.get('shadow_only') is not True or shadow.get('status') != 'shadow_ready':
        return result
    if shadow.get('production') != production:
        return result
    candidate = shadow.get('candidate')
    if not isinstance(candidate, dict) or not all(valid(candidate.get(k)) for k in _FIELDS):
        return result
    diagnostic = {k: candidate[k] for k in _FIELDS}
    # Optional fields are published only as a coherent extended group.
    if _extended_valid(candidate):
        for k in _EXTENDED:
            diagnostic[k] = deepcopy(candidate[k])
    curve = validated_curve(candidate)
    if curve is not None:
        diagnostic['rolling_energy_curve'] = curve
        diagnostic['curve_start'] = candidate['curve_start']
    details = candidate.get('learning_details')
    if isinstance(details, dict) and _extended_valid(candidate):
        checked = learning_details(details.get('baseline_kwh'), candidate[_FIELDS[0]], candidate['matured_matches'], details.get('baseline_mae_kwh'), details.get('adaptive_mae_kwh'))
        if checked is not None and checked == details:
            diagnostic['learning_details'] = checked
    # Calendar data stays separate from rolling totals and trust.
    outlook = candidate.get('provider_outlook')
    if isinstance(outlook, list) and outlook:
        try:
            today = date.fromisoformat(outlook[0]['date'])
            checked = provider_outlook(production.get('daily_forecast'), today)
            if checked is not None and checked == outlook:
                diagnostic['provider_outlook'] = deepcopy(checked)
        except (ValueError, TypeError, KeyError, OverflowError):
            pass
    quality = candidate.get('daily_accuracy')
    if _daily_accuracy_valid(quality):
        diagnostic['daily_accuracy'] = deepcopy(quality)
    result['diagnostic'] = diagnostic
    return result

_EXTENDED = ('projected_battery_soc_24h_percent', 'energy_plan',
             'forecast_trust_percent', 'rolling_planning_range',
             'matured_matches', 'forecast_quality_percent')

def _percent(value):
    return value is None or (valid(value) and value <= 100)

def _extended_valid(c):
    if not all(k in c for k in _EXTENDED):
        return False
    if not all(_percent(c[k]) for k in ('projected_battery_soc_24h_percent',
                                      'forecast_trust_percent', 'forecast_quality_percent')):
        return False
    plan = c['energy_plan']
    if not isinstance(plan, dict) or set(plan) != {'flexible_surplus_next_24h_kwh'}:
        return False
    surplus = plan['flexible_surplus_next_24h_kwh']
    if not valid(surplus) or surplus > c[_FIELDS[3]] + 1e-8:
        return False
    n = c['matured_matches']
    if type(n) is not int or n < 0:
        return False
    bounds = c['rolling_planning_range']
    if n < 20 and (bounds is not None or c['forecast_trust_percent'] is not None):
        return False
    if bounds is not None:
        if not isinstance(bounds, (list, tuple)) or len(bounds) != 2 or not all(valid(x) for x in bounds):
            return False
        if not bounds[0] <= c[_FIELDS[0]] <= bounds[1]:
            return False
    # Rolling trust is not daily forecast quality; do not fabricate the latter.
    return c['forecast_quality_percent'] is None


def _daily_accuracy_valid(q):
    return (isinstance(q, dict) and set(q) == {'completed_days', 'baseline_accuracy_percent', 'adaptive_accuracy_percent'}
            and type(q['completed_days']) is int and q['completed_days'] > 0
            and all(valid(q[k]) and q[k] <= 100 for k in ('baseline_accuracy_percent', 'adaptive_accuracy_percent')))
