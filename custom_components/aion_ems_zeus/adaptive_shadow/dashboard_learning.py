"""Detached rolling correction and measured error diagnostics, not daily quality."""
from math import isfinite
from .engine import valid

def learning_details(baseline, candidate, matches, baseline_mae, adaptive_mae):
    if not all(valid(v) for v in (baseline, candidate)) or type(matches) is not int or matches < 0:
        return None
    if matches == 0:
        if baseline_mae is not None or adaptive_mae is not None:
            return None
    elif not all(valid(v) for v in (baseline_mae, adaptive_mae)):
        return None
    delta = candidate - baseline
    percent = 100 * (delta / baseline) if baseline else None
    if percent is not None and not isfinite(percent):
        return None
    return dict(horizon='rolling_24h', baseline_kwh=baseline, candidate_kwh=candidate,
                correction_kwh=delta, correction_percent=percent, matured_matches=matches,
                baseline_mae_kwh=baseline_mae, adaptive_mae_kwh=adaptive_mae)
