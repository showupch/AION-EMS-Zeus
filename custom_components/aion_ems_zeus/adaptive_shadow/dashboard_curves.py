"""Validate detached rolling energy intervals; never publish official state."""
from datetime import timedelta, timezone
from math import fsum, isclose
from copy import deepcopy
from .engine import stamp, valid

FIELDS = {'solar_kwh':'expected_solar_next_24h_kwh', 'home_kwh':'expected_consumption_next_24h_kwh', 'import_kwh':'expected_grid_import_next_24h_kwh', 'export_kwh':'expected_grid_export_next_24h_kwh'}
ENERGY = tuple(FIELDS) + ('scheduled_kwh','charge_kwh','discharge_kwh','stored_kwh','loss_kwh')

def validated_curve(candidate):
    try:
        start=stamp(candidate['curve_start']).astimezone(timezone.utc)
        end=start+timedelta(hours=24)
        rows=candidate['rolling_energy_curve']
        if not isinstance(rows,list) or len(rows) not in (24,25): return None
        cursor=start
        for r in rows:
            if stamp(r['time']).astimezone(timezone.utc)!=cursor: return None
            h=r['hours']
            if not valid(h) or not 0<h<=1 or not all(valid(r[k]) for k in ENERGY): return None
            boundary=min(end,cursor.replace(minute=0,second=0,microsecond=0)+timedelta(hours=1))
            if not isclose(h,(boundary-cursor).total_seconds()/3600,rel_tol=0,abs_tol=1e-10): return None
            if not isclose(r['solar_kwh']+r['import_kwh']+r['discharge_kwh'],r['home_kwh']+r['scheduled_kwh']+r['export_kwh']+r['charge_kwh'],rel_tol=0,abs_tol=1e-8): return None
            cursor=boundary
        if cursor!=end: return None
        for k,v in FIELDS.items():
            if not valid(candidate[v]) or not isclose(fsum(r[k] for r in rows),candidate[v],rel_tol=0,abs_tol=1e-8): return None
        return deepcopy(rows)
    except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
        return None


def battery_curve_valid(candidate, battery):
    rows = validated_curve(candidate)
    if rows is None:
        return False
    try:
        cap = 0 if battery is None else battery['capacity_kwh']
        soc = 0 if battery is None else battery['soc_percent']
        if not valid(cap) or not valid(soc) or soc > 100 or (battery is not None and cap == 0):
            return False
        stored = cap * soc / 100
        for row in rows:
            expected = stored + row['charge_kwh'] - row['discharge_kwh'] - row['loss_kwh']
            stored = row['stored_kwh']
            if stored > cap + 1e-8 or not isclose(expected, stored, rel_tol=0, abs_tol=1e-8):
                return False
            if cap == 0 and any(row[k] != 0 for k in ('charge_kwh','discharge_kwh','loss_kwh')):
                return False
        end = candidate['projected_battery_soc_24h_percent']
        return end is None if cap == 0 else valid(end) and end <= 100 and isclose(end, stored / cap * 100, rel_tol=0, abs_tol=1e-8)
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
