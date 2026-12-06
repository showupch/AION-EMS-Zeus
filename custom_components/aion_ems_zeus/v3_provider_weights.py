"""Diagnostic candidate weights only; never consumed by production forecasts."""
from datetime import timedelta
from math import isfinite
from collections import defaultdict
from zoneinfo import ZoneInfo
from .v3_evidence_inventory import stamp


def audit(pairs, entity, now, timezone_name):
    out = dict(status='insufficient_training_evidence', mode='read_only_shadow', learning_enabled=False, production_applied=False, control_permission=False, accuracy_validated=False, minimum_hours=50, minimum_days=10, minimum_regime_hours=20, matched_hours=0, distinct_days=0, weights={'open_meteo':0.5,'meteoswiss':0.5}, regime_candidates={}, note='Exploratory inverse MAE candidate weights only; not applied to any forecast. Regime candidates require agreement between providers.')
    tz=ZoneInfo(timezone_name)
    rows={}; swiss=set()
    def valid(v): return type(v) in (int,float) and isfinite(v) and 0<=v<=2000
    for r in pairs:
        try:
            t=stamp(r['end_utc']); p=r['providers']; other=set(p)-{'open_meteo_direct_api'}
            if r['entity']!=entity or not t or not now-timedelta(days=90)<=t<=now or len(other)!=1 or len(p)!=2 or not valid(r['observed_w_m2']): continue
            k=next(iter(other)); a,b=p['open_meteo_direct_api'],p[k]
            if not all(valid(x['forecast_w_m2']) and timedelta(0)<t-timedelta(hours=1)-stamp(x['retrieved_at_utc'])<=timedelta(hours=6) for x in (a,b)): continue
            swiss.add(k); rows.setdefault(t,(abs(a['forecast_w_m2']-r['observed_w_m2']),abs(b['forecast_w_m2']-r['observed_w_m2']),a.get('regime') if a.get('regime')==b.get('regime') else None))
        except (KeyError,TypeError,ValueError): continue
    if len(swiss)>1:
        out['status']='ambiguous_provider_mapping'; return out
    out['matched_hours']=len(rows); out['distinct_days']=len({(t-timedelta(minutes=30)).astimezone(tz).date() for t in rows})
    if len(rows)<50 or out['distinct_days']<10: return out
    def weights(values):
        a=sum(x[0] for x in values); b=sum(x[1] for x in values)
        w=max(.2,min(.8,b/(a+b))) if a+b else .5
        return {'open_meteo':round(w,4),'meteoswiss':round(1-w,4)}
    out['status']='exploratory_candidate_available'; out['candidate_weights']=weights(list(rows.values()))
    groups=defaultdict(list)
    for r in rows.values():
        if r[2] in ('clear_sky','partly_cloudy','overcast','fog_reported','precipitation'): groups[r[2]].append(r)
    out['regime_candidates']={k:dict(hours=len(v),candidate_weights=weights(v)) for k,v in groups.items() if len(v)>=20}
    return out
