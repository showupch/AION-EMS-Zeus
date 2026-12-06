"""Conservative forecast opportunity and daylight condition normalization."""
import math


def positive_window(power_w, energy_kwh):
    return (math.isfinite(power_w) and math.isfinite(energy_kwh)
            and round(power_w, 1) > 0 and round(energy_kwh, 2) > 0)


def daylight_condition(condition, daylight_fraction):
    # Only fully daylight buckets qualify. Twilight and unavailable astronomy
    # retain the original provider condition; no numeric cloud is invented.
    if condition == 'clear-night' and daylight_fraction == 1.0:
        return 'sunny'
    return condition
