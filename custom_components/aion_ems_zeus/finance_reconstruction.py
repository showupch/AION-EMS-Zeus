"""Experimental conservative hourly allocation bounds; no HA dependencies.
Not a replacement for canonical financial evidence. All inputs in kWh.
"""
from math import isfinite

FIELDS = ('solar_energy_kwh','battery_discharge_energy_kwh','grid_import_energy_kwh',
          'house_energy_kwh','grid_export_energy_kwh','battery_charge_energy_kwh')

def number(x):
    return isinstance(x, (int,float)) and not isinstance(x,bool) and isfinite(x) and x >= 0

def reconstruct_bounds(row, *, uncertainty_kwh):
    """Bound allocations with an explicit externally justified residual budget.

    Treat residual as an unknown source/sink, not as solar or battery delivery.
    Bounds are conditional on compatible topology and measured channel totals;
    this does not model individual counter errors or certify net savings.
    """
    if not number(uncertainty_kwh) or uncertainty_kwh > .05:
        raise ValueError('Explicit uncertainty must be within existing 0.05 kWh gate')
    if row.get('other_generation_possible') or row.get('house_conflicts'):
        return {'status':'topology_unqualified'}
    values = [row.get(k) for k in FIELDS]
    if not all(number(v) for v in values):
        return {'status':'missing_or_invalid_meter'}
    s,b,g,h,e,c = values
    residual = s+b+g-h-e-c
    if abs(residual) > uncertainty_kwh:
        return {'status':'residual_rejected','residual_kwh':residual}
    unknown_supply = max(0.,-residual)
    unknown_sink = max(0.,residual)
    def bounds(source, alternatives):
        lower = max(0., h-alternatives-unknown_supply, source-e-c-unknown_sink)
        upper = min(source,h)
        return (min(lower,upper),upper)
    local = bounds(s+b,g)
    solar = bounds(s,b+g)
    battery = bounds(b,s+g)
    return {'status':'conditional_estimate_bounds','residual_kwh':residual,
            'solar_kwh':solar,'battery_kwh':battery,'local_kwh':local,
            'verified_net_benefit':None}


def priced_bounds(meter, rate):
    """Production uses only accumulated floating-point arithmetic uncertainty."""
    from math import ulp

    values = [meter.get(key) for key in FIELDS]
    if not all(number(value) for value in values):
        return "missing_or_invalid_meter", None
    budget = meter.get("_arithmetic_uncertainty_kwh")
    if not number(budget):
        return "counter_precision_unavailable", None
    uncertainty = min(.05, budget + 6 * ulp(sum(values)))
    result = reconstruct_bounds(meter, uncertainty_kwh=uncertainty)
    status = result["status"]
    if status != "conditional_estimate_bounds":
        return status, None
    if rate is None:
        return "matching_import_tariff_missing", None
    return status, {
        key: sorted(value * rate for value in result[f"{key}_kwh"])
        for key in ("solar", "battery", "local")
    }
