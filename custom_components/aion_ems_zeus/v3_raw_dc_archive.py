"""Prospective, uncalibrated DC evidence; never used for control or fitting."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from .v3_shadow_arrays import validate_arrays
from .v3_intelligent_model import dc, valid


def capture(outlook, configured, primary, lat, lon):
    arrays = validate_arrays(configured)
    geometry = [dict(a, entity_id=c.get('power_entity')) for a,c in zip(arrays,configured)]
    fingerprint = sha256(json.dumps([geometry,lat,lon],sort_keys=True).encode()).hexdigest()
    rows=[]
    for day in outlook.values():
        acquired=datetime.fromisoformat(day['retrieved_at_utc'])
        weather_stamp=day.get('secondary_retrieved_at_utc')
        if not weather_stamp: continue
        available=max(acquired,datetime.fromisoformat(weather_stamp))
        weather={}
        for w in day['secondary_weather_hours']:
            k=w['hour_end_utc']; weather[k]=None if k in weather else w
        for h in day['hourly_array_forecasts']:
            end=datetime.fromisoformat(h['hour_end_utc'])
            if available>=end-timedelta(hours=1): continue
            w=weather.get(h['hour_end_utc']) or {}
            t,v=w.get('temperature_c'),w.get('wind_m_s')
            if not (valid(t) and -90<=t<=70 and valid(v) and 0<=v<=100): continue
            poa=h['array_poa_wh_m2']
            if len(poa)!=len(arrays) or not all(valid(p) and p>=0 for p in poa): continue
            rows.append(dict(hour_end_utc=end.isoformat(),radiation_retrieved_at_utc=acquired.isoformat(),weather_available_at_utc=weather_stamp,temperature_c=t,wind_m_s=v,ghi_wh_m2=h['ghi_wh_m2'],arrays=[dict(entity_id=a['entity_id'],poa_wh_m2=p,module_temperature_c=t+p/(25+6.84*v),predicted_dc_kwh=dc(a['capacity_kwp'],p,t,v)) for a,p in zip(geometry,poa)]))
    if not rows: return None
    return dict(retrieved_at_utc=available.isoformat(),geometry_fingerprint=fingerprint,geometry=geometry,latitude=lat,longitude=lon,radiation_source='open_meteo_direct_api',thermal_weather_source=primary,model_revision='raw-dc-evidence-v1',issue_time_verified=False,rows=rows)


def retain(existing,new,now):
    cutoff=now-timedelta(days=90); result={}
    for c in [*existing,new]:
        if not isinstance(c,dict): continue
        try:
            t=datetime.fromisoformat(c['retrieved_at_utc'])
            if cutoff<=t<=now: result.setdefault((t,c['geometry_fingerprint']),c)
        except (KeyError,TypeError,ValueError): continue
    return [result[k] for k in sorted(result)[-1200:]]


def summary(captures, status):
    return dict(status=status,mode='read_only_shadow',learning_enabled=False,production_applied=False,control_permission=False,accuracy_validated=False,capture_count=len(captures),hour_count=sum(len(c['rows']) for c in captures),latest_utc=captures[-1]['retrieved_at_utc'] if captures else None,measurement_basis_verified=False,eligible_calibration_hours=0,note='Prospective raw DC predictions; thermal weather from primary provider. Measurement basis and historical geometry not verified; no fitting.')
