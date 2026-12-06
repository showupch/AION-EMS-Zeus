"""Read-only comparison of native and detached battery policy projections."""
from math import isclose
from .native_energy import native_simulate
from .energy_shadow import simulate


def audit(rows, start, battery, solar_limit_w):
    """Reject unsupported native policies; never publish or dispatch controls."""
    native = native_simulate(rows, start, battery, solar_limit_w)
    reference = simulate(rows, start, battery, solar_limit_w)
    for key in ('solar_kwh','home_kwh','scheduled_kwh','charge_kwh',
                'discharge_kwh','export_kwh','import_kwh','loss_kwh'):
        if not isclose(native[key], reference[key], rel_tol=1e-9, abs_tol=1e-8):
            raise ValueError('native policy mismatch: '+key)
    if len(native['timeline']) != len(reference['timeline']):
        raise ValueError('timeline mismatch')
    for a,b in zip(native['timeline'], reference['timeline']):
        if a['time'] != b['time']:
            raise ValueError('timestamp mismatch')
        for key in ('stored_kwh','charge_kwh','discharge_kwh','import_kwh','export_kwh'):
            if not isclose(a[key],b[key],rel_tol=1e-9,abs_tol=1e-8):
                raise ValueError('interval policy mismatch: '+key)
    return {'shadow_only': True, 'projection': native}
