"""Experimental conservative forecast blend; never used for control."""
import math

def valid(x):
    return type(x) in (int,float) and math.isfinite(x) and x >= 0

def blend(a,b,v2,diffuse):
    if not valid(a) or not valid(b):
        raise ValueError('invalid provider energy')
    mean=(a+b)/2
    spread=abs(a-b)/mean if mean else 0.
    if not valid(v2):
        return mean, 'provider_mean_no_baseline', 1.
    # Conservative experimental policy, not a fitted accuracy claim.
    if spread >= .30 or not valid(diffuse) or diffuse >= .80:
        return v2, 'uncertain_weather_v2_fallback', 0.
    # Agreement is not independent evidence when both providers share a high bias.
    # Provisional guard: both estimates exceed twice the protected baseline.
    # Avoid a ratio test at zero, where a valid zero baseline is ambiguous.
    if v2 > 0 and min(a,b) >= 2*v2:
        # Minimax absolute-error estimate over the scenario interval
        # [V2, lower provider]. This interval is not a confidence interval.
        lower = min(a,b)
        candidate = v2 + (lower-v2)/2
        weight = (candidate-v2)/(mean-v2)
        return candidate, 'shared_provider_excess_conservative_midpoint', weight
    return (v2+mean)/2, 'baseline_provider_blend', .5
