"""Read-only paired daily validation; no model promotion or fitting."""
from datetime import date, datetime
from math import sqrt
from zoneinfo import ZoneInfo
from .v3_shadow_actual_audit import AUTHORITATIVE_METHOD, valid_forecast

MODELS = ('open_meteo', 'meteoswiss', 'adaptive', 'intelligent')


def audit(rows, actuals, today, zone):
    out = dict(status='awaiting_matched_days', mode='read_only_shadow', learning_enabled=False,
               production_applied=False, control_permission=False, accuracy_validated=False,
               minimum_days=30, provider_issue_time_verified=False, models={}, common_days=0, common_mae={},
               note='Prospective paired dates only; latest eligible pre-day capture; positive bias means overprediction. No promotion.')
    actual = {}
    conflicts = set()
    for r in actuals:
        d, a = r.get('date'), r.get('solar_energy_kwh')
        if r.get('solar_energy_kwh_method') != AUTHORITATIVE_METHOD or not r.get('solar_energy_kwh_source') or not valid_forecast(a):
            continue
        if d in actual and actual[d] != a: conflicts.add(d)
        actual[d] = a
    pairs = {m:{} for m in MODELS}
    for r in rows:
        try:
            d = r['target_date_local']; target = date.fromisoformat(d)
            stamp = datetime.fromisoformat(r['retrieved_at_utc'])
            if stamp.utcoffset() is None or target >= today or stamp.astimezone(ZoneInfo(zone)).date() >= target or d not in actual or d in conflicts: continue
            base = r.get('forecast_v2_kwh')
            if not valid_forecast(base): continue
            for m in MODELS:
                v = r.get('forecast_v3_kwh') if m == 'open_meteo' else (r.get('forward_candidates') or {}).get(m)
                if not valid_forecast(v): continue
                if d not in pairs[m] or stamp > pairs[m][d][0]: pairs[m][d] = (stamp, base-actual[d], v-actual[d])
        except (ValueError, TypeError, KeyError, OverflowError): continue
    common = set.intersection(*(set(p) for p in pairs.values()))
    out['common_days'] = len(common)
    for m, p in pairs.items():
        n = len(p); result = dict(days=n, mae=None, rmse=None, bias=None, v2_mae=None, skill=None)
        if n:
            e = [x[2] for x in p.values()]; b = sum(abs(x[1]) for x in p.values())/n
            mae = sum(map(abs,e))/n
            result.update(mae=round(mae,3), rmse=round(sqrt(sum(x*x for x in e)/n),3), bias=round(sum(e)/n,3), v2_mae=round(b,3), skill=round(1-mae/b,4) if b else None)
        out['models'][m] = result
    if common:
        out['common_mae'] = {m: round(sum(abs(p[d][2]) for d in common)/len(common),3) for m,p in pairs.items()}
    if any(pairs.values()): out['status']='exploratory_comparisons'
    if len(common)>=30: out['status']='evaluation_gate_reached'
    return out
