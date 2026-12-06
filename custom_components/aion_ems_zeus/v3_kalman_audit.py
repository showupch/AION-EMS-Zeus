"""Research-only scalar gain estimates, replayed from frozen persistent evidence."""
from datetime import timedelta
from math import isfinite, sqrt
from zoneinfo import ZoneInfo
from .v3_dc_match_archive import VERIFIED_DC, stamp, num


def estimate(rows, tz):
    # Conflicting duplicate observations are excluded, not counted twice.
    unique = {}; conflicts = set()
    for t, ratio in rows:
        if t in unique and unique[t] != ratio: conflicts.add(t)
        unique[t] = ratio
    rows = sorted((t, r) for t,r in unique.items() if t not in conflicts)
    days = len({(t-timedelta(minutes=30)).astimezone(tz).date() for t,r in rows})
    out = dict(hours=len(rows), days=days, operational_factor=1.0, candidate_factor=None, candidate_sigma=None)
    if len(rows)<50 or days<10: return out
    x,p = 1., .04
    accepted=0; accepted_days=set()
    for t,z in rows:
        p += .0001
        if abs(z-x)>3*sqrt(p+.09): continue
        k=p/(p+.09); x=max(.5,min(1.5,x+k*(z-x))); p=(1-k)*p
        accepted+=1; accepted_days.add((t-timedelta(minutes=30)).astimezone(tz).date())
    out['accepted_updates']=accepted
    if accepted>=50 and len(accepted_days)>=10:
        out.update(candidate_factor=round(x,5),candidate_sigma=round(sqrt(p),5))
    return out


def audit(pairs, dc_rows, entity, primary, geometry, now, timezone_name):
    tz=ZoneInfo(timezone_name)
    keys=['open_meteo_direct_api',primary] if primary and primary!='open_meteo_direct_api' else ['open_meteo_direct_api']
    providers={k:[] for k in keys}; arrays={k:[] for k in sorted(VERIFIED_DC)}
    def valid_time(t): return t is not None and now-timedelta(days=90)<=t<=now and not (t.minute or t.second or t.microsecond)
    for r in pairs:
        try:
            t=stamp(r['end_utc']); actual=r['observed_w_m2']; p=r['providers']
            if r['entity']!=entity or not valid_time(t) or len(keys)!=2 or set(p)!=set(keys) or not num(actual) or not 0<=actual<=2000: continue
            if not all(num(p[k]['forecast_w_m2']) and 50<=p[k]['forecast_w_m2']<=2000 and timedelta(0)<t-timedelta(hours=1)-stamp(p[k]['retrieved_at_utc'])<=timedelta(hours=6) for k in keys): continue
            for k in keys: providers[k].append((t,actual/p[k]['forecast_w_m2']))
        except (KeyError,TypeError,ValueError): continue
    for r in dc_rows:
        try:
            t=stamp(r['hour_end_utc']); k=r['entity_id']; a=r['measured_dc_kwh']; p=r['predicted_dc_kwh']
            if k not in arrays or not geometry or r['geometry_fingerprint']!=geometry or r['model_revision']!='raw-dc-evidence-v1' or not valid_time(t): continue
            if r['coverage_seconds']!=3600 or not num(a) or not num(p) or a<0 or p<.1: continue
            if any(stamp(r[f])>=t-timedelta(hours=1) for f in ('retrieved_at_utc','radiation_retrieved_at_utc','weather_available_at_utc')): continue
            arrays[k].append((t,a/p))
        except (KeyError,TypeError,ValueError): continue
    results=[dict(source=k,**estimate(v,tz)) for k,v in providers.items()]+[dict(source=k,**estimate(v,tz)) for k,v in arrays.items()]
    return dict(status='exploratory_candidate_available' if any(r['candidate_factor'] is not None for r in results) else 'insufficient_training_evidence',mode='read_only_shadow',learning_enabled=False,production_applied=False,control_permission=False,accuracy_validated=False,minimum_hours=50,minimum_days=10,sources=results,note='Deterministic replay of persistent evidence; experimental gain and state sigma, not forecast uncertainty. Full-hour DC only; no application.')
