"""Experimental physical DC model; no production or control dependencies."""
import math
from datetime import datetime, date, timedelta, time, timezone
from zoneinfo import ZoneInfo
from .v3_adaptive_model import evaluate, secondary_components
from .v3_shadow_arrays import hourly_poa, validate_arrays
REVISION = 'intelligent-physical-shadow-v2'

def valid(x):
    return type(x) in (int,float) and math.isfinite(x)

def dc(cap, poa, temp, wind):
    return max(0., cap*poa/1000*(1-.0034*(temp+poa/(25+6.84*wind)-25)))

def factors(history, target, geometry):
    rows = sorted((r for r in history if r['geometry']==geometry and 0 < (target-date.fromisoformat(r['date'])).days <=60), key=lambda r:r['date'])
    n=len(geometry); neutral=[1.]*n
    def fit(rs):
        if len(rs)<7:return neutral[:]
        return [max(.75,min(1.5,sum(r['actual'][i] for r in rs)/sum(r['base'][i] for r in rs))) if sum(r['base'][i] for r in rs)>0 else 1. for i in range(n)]
    errors=[]
    for j,r in enumerate(rows):
        day=date.fromisoformat(r['date'])
        if (target-day).days>30 or j<7:continue
        f=fit(rows[:j]); errors.append(([abs(b-a) for b,a in zip(r['base'],r['actual'])],[abs(b*k-a) for b,k,a in zip(r['base'],f,r['actual'])]))
    f=fit(rows)
    return [1+.5*(f[i]-1) if len(errors)>=7 and sum(e[0][i] for e in errors)>0 and sum(e[1][i] for e in errors)<=.9*sum(e[0][i] for e in errors) else 1. for i in range(n)],len(rows),len(errors)

def geometry_key(arrays):
    return [[a[k] for k in ('capacity_kwp','azimuth_deg','tilt_deg')] for a in arrays]

def observed(report,lat,lon):
    if not report.get('day_completed'):return None
    day=date.fromisoformat(report['date_local']); zone=ZoneInfo(report['timezone']); start=datetime.combine(day,time.min,zone).astimezone(timezone.utc); end=datetime.combine(day+timedelta(days=1),time.min,zone).astimezone(timezone.utc)
    if [datetime.fromisoformat(h['hour_end_utc']) for h in report['hours']] != [start+timedelta(hours=i+1) for i in range(int((end-start).total_seconds()/3600))]:return None
    arrays=validate_arrays(report['pv_arrays']); base=[0.]*len(arrays); actual=base[:]
    for h in report['hours']:
        g,t,w=(h.get(k) for k in ('observed_ghi_wh_m2','observed_temperature_c','observed_wind_speed_m_s'))
        a=[x.get('measured_dc_kwh') for x in h['arrays']]
        if not all(valid(x) for x in [g,t,w,*a]) or len(a)!=len(arrays) or g<0 or w<0 or any(x<0 for x in a):return None
        stamp=datetime.fromisoformat(h['hour_end_utc']); p=hourly_poa(*secondary_components(g,stamp,lat,lon),stamp,lat,lon,arrays)
        for i,x in enumerate(arrays):base[i]+=dc(x['capacity_kwp'],p[i],t,w);actual[i]+=a[i]
    if not report['hours'] or sum(base)<=0:return None
    return dict(date=report['date_local'],geometry=geometry_key(arrays),base=base,actual=actual)

def forecast(report,lat,lon,history):
    gate=evaluate(report,lat,lon,require_v2=False)
    if gate.get('candidate_kwh') is None:return None
    arrays=validate_arrays(report['pv_arrays']); geom=geometry_key(arrays); totals=[0.]*len(arrays)
    temperature_hours = wind_hours = 0
    for h in report['hours']:
        t, w = h.get("forecast_temperature_c"), h.get("forecast_wind_m_s")
        has_t = valid(t) and -90 <= t <= 70
        has_w = valid(w) and 0 <= w <= 100
        temperature_hours += has_t
        wind_hours += has_w
        t, w = (t if has_t else 10), (w if has_w else 1)
        stamp=datetime.fromisoformat(h['hour_end_utc']); a=hourly_poa(h['ghi_wh_m2'],h['dni_wh_m2'],h['dhi_wh_m2'],stamp,lat,lon,arrays); b=hourly_poa(*secondary_components(h['meteoswiss_ghi_wh_m2'],stamp,lat,lon),stamp,lat,lon,arrays)
        for i,x in enumerate(arrays):totals[i]+=(dc(x['capacity_kwp'],a[i],t,w)+dc(x['capacity_kwp'],b[i],t,w))/2
    f,n,m=factors(history,date.fromisoformat(report['date_local']),geom); corrected=[v*k for v,k in zip(totals,f)]
    return dict(date=report['date_local'],capture=gate['capture'],base_dc_kwh=round(sum(totals),4),candidate_dc_kwh=round(sum(corrected),4),candidate_kwh=round(.96*sum(corrected),4),array_base_dc_kwh=totals,array_corrected_dc_kwh=corrected,correction_factors=f,training_days=n,validation_days=m,assumed_ambient_c=10,assumed_wind_m_s=1,ac_proxy_efficiency=.96,weather_temperature_forecast_available=temperature_hours==len(report["hours"]),forecast_temperature_hours=temperature_hours,forecast_wind_hours=wind_hours,forecast_expected_hours=len(report["hours"]),forecast_weather_source="captured_primary_weather_shared_by_both_radiation_scenarios",model_revision=REVISION,v2=gate['v2'],v3=gate['v3'],issue_time_verified=gate['issue_time_verified'])
