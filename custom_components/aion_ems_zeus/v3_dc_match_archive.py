"""Prospective DC comparisons; never fit or apply corrections."""
from datetime import datetime, timedelta, timezone
from collections import Counter
from math import isfinite
from hashlib import sha256
import json
from .v3_shadow_arrays import validate_arrays

# Explicitly confirmed MPPT measurement sources for this experimental installation.
VERIFIED_DC = frozenset(('sensor.symo_20_0_3_m_1_mppt_1_dc_power', 'sensor.symo_20_0_3_m_1_mppt_2_dc_power'))

def fingerprint(arrays, lat, lon):
    geometry = [dict(a, entity_id=c.get('power_entity')) for a,c in zip(validate_arrays(arrays), arrays)]
    return sha256(json.dumps([geometry,lat,lon],sort_keys=True).encode()).hexdigest()

def stamp(value):
    try:
        t = datetime.fromisoformat(value)
        return t.astimezone(timezone.utc) if t.utcoffset() is not None else None
    except (TypeError, ValueError): return None

def num(v):
    return type(v) in (int,float) and isfinite(v)

def match(captures, hours, samples, now):
    result=[]; counts=Counter(stamp(h.get('hour_end_utc')) for h in hours)
    tagged=[(stamp(s.get('time_utc')),s.get('geometry_fingerprint')) for s in samples]
    for h in hours:
        end=stamp(h.get('hour_end_utc'))
        if end is None or end>now or counts[end]!=1 or end.minute or end.second or end.microsecond: continue
        start=end-timedelta(hours=1)
        # Include bracketing samples used by trapezoidal integration.
        tags=[f for t,f in tagged if t is not None and start-timedelta(seconds=120)<=t<=end+timedelta(seconds=120)]
        if not tags or not tags[0] or any(f!=tags[0] for f in tags): continue
        times=[t for t,f in tagged if t is not None and start<=t<=end]
        if len(set(times))<55 or min(times)>start+timedelta(minutes=2) or max(times)<end-timedelta(minutes=2): continue
        fp=tags[0]
        candidates=[]
        for c in captures:
            retrieved=stamp(c.get('retrieved_at_utc'))
            if c.get('geometry_fingerprint')!=fp or retrieved is None or retrieved>=start: continue
            rows=[r for r in c.get('rows',[]) if stamp(r.get('hour_end_utc'))==end]
            if len(rows)!=1: continue
            r=rows[0]; rad=stamp(r.get('radiation_retrieved_at_utc')); weather=stamp(r.get('weather_available_at_utc'))
            t,v=r.get('temperature_c'),r.get('wind_m_s')
            if rad is None or weather is None or max(rad,weather)>=start or not (num(t) and -90<=t<=70 and num(v) and 0<=v<=100): continue
            candidates.append((retrieved,c,r))
        if not candidates: continue
        retrieved,c,r=max(candidates,key=lambda x:x[0])
        for e in h.get('arrays',[]):
            entity=e.get('entity_id'); cov=e.get('coverage_seconds'); measured=e.get('measured_kwh')
            if entity not in VERIFIED_DC or not (num(cov) and 3300<=cov<=3600 and num(measured) and measured>=0): continue
            if sum(a.get('entity_id')==entity for a in h['arrays'])!=1 or sum(a.get('entity_id')==entity for a in c.get('geometry',[]))!=1: continue
            pred=[a for a in r.get('arrays',[]) if a.get('entity_id')==entity]
            if len(pred)!=1: continue
            p=pred[0].get('predicted_dc_kwh')
            if not num(p) or p<=0: continue
            result.append(dict(hour_end_utc=end.isoformat(),entity_id=entity,geometry_fingerprint=fp,retrieved_at_utc=retrieved.isoformat(),predicted_dc_kwh=p,measured_dc_kwh=measured,coverage_seconds=cov,temperature_c=t,wind_m_s=v,radiation_source=c.get('radiation_source'),thermal_weather_source=c.get('thermal_weather_source'),radiation_retrieved_at_utc=rad.isoformat(),weather_available_at_utc=weather.isoformat(),model_revision=c.get('model_revision')))
    return result

def retain(old,new,now):
    rows={}
    for r in [*old,*new]:
        t=stamp(r.get('hour_end_utc'))
        if t is not None and now-timedelta(days=90)<t<=now:
            rows.setdefault((t,r.get('entity_id')),r)
    return [rows[k] for k in sorted(rows)[-4320:]]

def summary(rows,status):
    return dict(status=status,mode='read_only_shadow',learning_enabled=False,production_applied=False,control_permission=False,accuracy_validated=False,comparison_count=len(rows),arrays=[dict(entity_id=e,matched_hours=sum(r['entity_id']==e for r in rows),operational_factor=1.0,candidate_factor=None) for e in sorted(VERIFIED_DC)],note='Prospective geometry-tagged DC comparisons only; partial coverage retained, no fitting. Other measurement sources excluded.')
