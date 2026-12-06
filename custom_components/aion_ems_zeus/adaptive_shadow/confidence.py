"""Offline calendar-day evidence diagnostics; never publishes or controls devices."""
from datetime import date, datetime, time, timedelta
from math import ceil, fsum
from statistics import mean
from .engine import Engine, valid, stamp
from .reference.forecast_v2_guard import verified_v2_reference

MIN_MATCHES = 20
WINDOW = 90

def diagnostics(config, summary, target, received, records, prediction, model_id):
    """Records must be trusted, immutable forward captures, not reconstructed forecasts.
    Quality is a gate, not a calibrated probability. Calendar-day only.
    """
    e = Engine(config)
    now = stamp(received)
    day = date.fromisoformat(target)
    ref = verified_v2_reference(summary, target, now)
    ready = bool(ref and valid(prediction) and day == now.astimezone(e.zone).date()+timedelta(days=1))
    out = dict(shadow_only=True,horizon='calendar_day',quality_status='verified_inputs' if ready else 'invalid_inputs',quality_percent=None,trust_percent=None,planning_range=None,matured_matches=0,baseline_mae=None,adaptive_mae=None)
    if not ready: return out
    seen=set(); eligible=[]
    for r in records:
        try:
            d=date.fromisoformat(r['day'])
            if r['fingerprint']!=e.key or r['model_id']!=model_id or r['source']!=config['actual_source'] or r['verified'] is not True: continue
            if not day-timedelta(days=WINDOW)<=d<day: continue
            capture=stamp(r['captured']); available=stamp(r['actual_available'])
            if not e.cutoff(d)-timedelta(hours=24)<=capture<=e.cutoff(d): continue
            if not datetime.combine(d+timedelta(days=1),time.min,e.zone)<=available<=now: continue
            if not all(valid(r[k]) for k in ('baseline','prediction','actual')): continue
            if d in seen:
                out['quality_status']='ambiguous_history'; return out
            seen.add(d); eligible.append(r)
        except (KeyError,ValueError,TypeError,OverflowError): continue
    out['matured_matches']=len(eligible)
    if not eligible: return out
    errors=[r['actual']-r['prediction'] for r in eligible]
    out['baseline_mae']=mean(abs(r['actual']-r['baseline']) for r in eligible)
    out['adaptive_mae']=mean(map(abs,errors))
    if len(eligible)<MIN_MATCHES: return out
    total=fsum(r['actual'] for r in eligible)
    if total>0: out['trust_percent']=100*max(0,1-fsum(map(abs,errors))/total)
    # Empirical symmetric residual envelope, not a guaranteed coverage probability.
    radius=sorted(map(abs,errors))[ceil(.8*len(errors))-1]
    out['planning_range']=[max(0,prediction-radius),prediction+radius]
    return out
