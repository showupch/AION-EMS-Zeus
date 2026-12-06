"""Exploratory common-hour radiation comparison, never a training input."""
from datetime import datetime, timedelta, timezone
from math import isfinite, sqrt
from collections import defaultdict
from .v3_weather_regimes import classify
from .v3_shadow_geometry import solar_position
from .v3_evidence_inventory import stamp


def audit(captures, samples, entity, now, latitude, longitude, hourly=None, pairs=None, new_pairs=None):
    out = dict(status='awaiting_common_daylight_hours', mode='read_only_shadow', learning_enabled=False, production_applied=False, control_permission=False, accuracy_validated=False, provider_issue_time_verified=False, matched_hours=0, sources=[], measurement_entity=entity, lead_window_hours='0–6 before interval start', note='Exploratory minute-sample means (>=55 distinct minutes); common daylight hours only; latest eligible retrieval per source; provider issue time unknown.')
    from .v3_irradiance_archive import observations
    rows = hourly if hourly is not None else observations(samples, entity, now)
    observed = {stamp(r['end_utc']): r['mean_w_m2'] for r in rows if r['entity']==entity and r['minutes']>=55 and solar_position(stamp(r['end_utc'])-timedelta(minutes=30),latitude,longitude)['elevation_deg']>=5}
    out['observed_daylight_hours']=len(observed)
    selected=defaultdict(dict)
    for c in captures:
        source=c.get('source'); retrieved=stamp(c.get('retrieved_at_utc'))
        if not retrieved or not (source=='open_meteo_direct_api' or c.get('source_name')=='Opendata Weather'): continue
        for row in c.get('rows',[]):
            t=stamp(row.get('target_utc')); v=row.get('global_radiation')
            if t not in observed or type(v) not in (int,float) or not isfinite(v) or not 0<=v<=2000: continue
            lead=t-timedelta(hours=1)-retrieved
            if not timedelta(0)<lead<=timedelta(hours=6): continue
            old=selected[source].get(t)
            if old is None or retrieved>old[0]: selected[source][t]=(retrieved,v,row)
    # Only compare the direct feed and one native MeteoSwiss source; ambiguous mappings are not ranked.
    swiss=sorted(k for k in selected if k!='open_meteo_direct_api')
    frozen = {stamp(r['end_utc']): r for r in (pairs or []) if r['entity']==entity and stamp(r['end_utc']) in observed}
    if len(swiss)==1 and 'open_meteo_direct_api' in selected:
        keys=['open_meteo_direct_api',swiss[0]]
        for t in sorted(set(selected[keys[0]]) & set(selected[keys[1]])):
            if t in frozen: continue
            row=dict(entity=entity,end_utc=t.isoformat(),observed_w_m2=observed[t],providers={k:dict(retrieved_at_utc=selected[k][t][0].isoformat(),forecast_w_m2=selected[k][t][1],regime=classify(selected[k][t][2],solar_position(t-timedelta(minutes=30),latitude,longitude)['elevation_deg'],True)) for k in keys})
            frozen[t]=row
            if new_pairs is not None: new_pairs.append(row)
    swiss=sorted({k for r in frozen.values() for k in r['providers'] if k!='open_meteo_direct_api'})
    if len(swiss)!=1: return out
    keys=['open_meteo_direct_api',swiss[0]]
    common=sorted(t for t,r in frozen.items() if all(k in r['providers'] for k in keys)); out['matched_hours']=len(common)
    if not common: return out
    def metrics(times, source):
        errors=[frozen[t]['providers'][source]['forecast_w_m2']-frozen[t]['observed_w_m2'] for t in times]; total=sum(frozen[t]['observed_w_m2'] for t in times); n=len(times)
        return dict(hours=n,mae_w_m2=round(sum(map(abs,errors))/n,2),rmse_w_m2=round(sqrt(sum(e*e for e in errors)/n),2),bias_w_m2=round(sum(errors)/n,2),bias_percent=round(100*sum(errors)/total,2) if total>0 else None)
    for source in keys:
        groups=defaultdict(list)
        for t in common:
            groups[frozen[t]['providers'][source]['regime']].append(t)
        out['sources'].append(dict(source=source,**metrics(common,source),forecast_regimes={k:metrics(v,source) for k,v in sorted(groups.items())}))
    out['status']='exploratory_comparison_available'
    return out
