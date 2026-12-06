"""Pure read-only adapter for V3 Lab day exports; no HA registration or writes."""
import math
from datetime import datetime, date, time, timedelta, timezone
from zoneinfo import ZoneInfo


from .v3_shadow_arrays import hourly_poa, validate_arrays
from .v3_shadow_geometry import solar_position

from .v3_guarded_blend import blend

REVISION = "adaptive-guarded-blend-v5"

def secondary_components(ghi, end, latitude, longitude):
    # Erbs hourly diffuse fraction using extraterrestrial horizontal irradiation.
    cosines = [max(0., math.cos(math.radians(solar_position(end-timedelta(seconds=60*(i+.5)), latitude, longitude)["zenith_deg"]))) for i in range(60)]
    cz = sum(cosines)/60
    if cz <= 0:
        if ghi > 2: raise ValueError("secondary radiation at night")
        return 0., 0., 0.
    extra = 1367*(1+.033*math.cos(2*math.pi*end.timetuple().tm_yday/365))*cz
    kt = min(1., ghi/extra)
    fraction = 1-.09*kt if kt<=.22 else (.9511-.1604*kt+4.388*kt**2-16.638*kt**3+12.336*kt**4 if kt<=.8 else .165)
    direct = min(ghi*(1-max(0.,min(1.,fraction))), 1367*cz)
    return ghi, direct/cz, ghi-direct

def evaluate(report, latitude, longitude, *, require_v2=True):
    day=date.fromisoformat(report['date_local']); zone=ZoneInfo(report['timezone'])
    start=datetime.combine(day,time.min,zone).astimezone(timezone.utc)
    end=datetime.combine(day+timedelta(days=1),time.min,zone).astimezone(timezone.utc)
    out=dict(model_revision=REVISION,date=str(day),mode='read_only_shadow',production_applied=False,control_permission=False,accuracy_validated=False,candidate_kwh=None,status='insufficient_evidence',training_days=0,correction_factor=1.0)
    try:
        capture=datetime.fromisoformat(report['forecast_captured_at_utc'])
        if not (capture.utcoffset() is not None and capture<start): raise ValueError("invalid evidence")
        secondary = datetime.fromisoformat(report['secondary_weather_captured_at_utc'])
        if not (secondary.utcoffset() is not None and capture <= secondary < start): raise ValueError('invalid secondary capture')
        if not (report['forecast_basis']=='pre_day_capture' and report['forecast_capture_kind'] in (('paired',) if require_v2 else ('paired', 'v3_only'))): raise ValueError("invalid evidence")
        if not (report['model_revision']=='v3-isotropic-hourly-1'): raise ValueError("invalid evidence")
        hours=report['hours']; expected=[start+timedelta(hours=i+1) for i in range(int((end-start).total_seconds()/3600))]
        stamps=[datetime.fromisoformat(h['hour_end_utc']) for h in hours]
        if not (stamps==expected): raise ValueError("invalid evidence")
        def valid(v): return type(v) in (int,float) and math.isfinite(v) and v>=0
        if require_v2 and not valid(report.get('forecast_v2_kwh')): raise ValueError('invalid V2 reference')
        arrays=report['pv_arrays']
        if not (arrays and all(valid(a['capacity_kwp']) and valid(a['tilt_deg']) and a['tilt_deg']<=90 for a in arrays)): raise ValueError("invalid evidence")
        arrays=validate_arrays(arrays)
        if not all(valid(h.get(k)) for h in hours for k in ('ghi_wh_m2','meteoswiss_ghi_wh_m2','dhi_wh_m2','dni_wh_m2')): raise ValueError("invalid evidence")
        g=sum(h['ghi_wh_m2'] for h in hours); d=sum(h['dhi_wh_m2'] for h in hours)
        if d>1.01*g: raise ValueError("invalid evidence")
        a=0.; b=0.
        for h, stamp in zip(hours, expected):
            pa=hourly_poa(h['ghi_wh_m2'],h['dni_wh_m2'],h['dhi_wh_m2'],stamp,latitude,longitude,arrays)
            gb,nb,db=secondary_components(h['meteoswiss_ghi_wh_m2'],stamp,latitude,longitude)
            pb=hourly_poa(gb,nb,db,stamp,latitude,longitude,arrays)
            a+=sum(.8*x['capacity_kwp']*v/1000 for x,v in zip(arrays,pa))
            b+=sum(.8*x['capacity_kwp']*v/1000 for x,v in zip(arrays,pb))
        mean=(a+b)/2
        base, policy, weight = blend(a,b,report.get("forecast_v2_kwh"),d/g if g else None)
        out.update(status='experimental_unvalidated',capture=report['forecast_captured_at_utc'],v2=report.get('forecast_v2_kwh'),v3=report.get('forecast_v3_kwh'),candidate_kwh=round(base,4),provider_a_kwh=round(a,4),provider_b_kwh=round(b,4),diffuse_fraction=d/g if g else None,secondary_radiation_method="estimated_erbs_hourly",provider_disagreement=abs(a-b)/mean if mean else 0,raw_provider_mean_kwh=round(mean,4),forecast_policy=policy,provider_mean_weight=weight,issue_time_verified=report.get('forecast_issue_time_verified',False))
    except (AssertionError,KeyError,TypeError,ValueError,OverflowError): pass
    return out

