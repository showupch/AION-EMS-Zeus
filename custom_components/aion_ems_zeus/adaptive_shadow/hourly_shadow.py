"""Detached hourly projection; no publication or control. One-hour UTC intervals."""
from copy import deepcopy
from datetime import timedelta, datetime, time, timezone, date
from math import fsum, isclose
from .engine import Engine, stamp, valid
from .reference.forecast_v2_guard import inspect_v2_reference
from .shadow_adapter import ShadowAdapter

class GuardedAdapter(ShadowAdapter):
    def capture(self, summary, captured, at):
        try:
            cfg=Engine(self.config_provider()); now=stamp(at)
            target=(now.astimezone(cfg.zone).date()+timedelta(days=1)).isoformat()
            rows=[r for r in summary['daily_forecast'] if r['date']==target]
            if len(rows)!=1: raise ValueError('ambiguous day')
            ref,diag=inspect_v2_reference(summary,target,now)
            if ref is None: return dict(status=diag['reason'],shadow_only=True)
            if stamp(captured)!=stamp(ref['forecast_v2_generated_at']): raise ValueError('capture mismatch')
            if not valid(rows[0]['expected_solar_kwh']) or not isclose(rows[0]['expected_solar_kwh'],ref['forecast_v2_kwh'],abs_tol=.005): raise ValueError('baseline mismatch')
            s=deepcopy(summary); next(r for r in s['daily_forecast'] if r['date']==target)['expected_solar_kwh']=ref['forecast_v2_kwh']
            return super().capture(s,captured,at)
        except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
            return dict(status='invalid_snapshot',shadow_only=True)

def project(rows, target, baseline, candidate, zone, start):
    """Require full target day and rolling horizon; preserve zero slots and other days."""
    if not valid(baseline) or not valid(candidate): raise ValueError('invalid energy')
    d=date.fromisoformat(target); utc=timezone.utc
    lo=datetime.combine(d,time(),zone).astimezone(utc); hi=datetime.combine(d+timedelta(days=1),time(),zone).astimezone(utc)
    start=stamp(start).astimezone(utc); out=deepcopy(rows); indexed={}
    for r in out:
        t=stamp(r['time']).astimezone(utc)
        if t in indexed or t.minute or t.second or t.microsecond or not valid(r['solar_power_w']): raise ValueError('invalid hour')
        indexed[t]=r
    def slots(a,b):
        return [a+timedelta(hours=i) for i in range(int((b-a).total_seconds()/3600))]
    day=slots(lo,hi); rolling=slots(start,start+timedelta(hours=24))
    if start.minute or start.second or start.microsecond or any(t not in indexed for t in day+rolling): raise ValueError('incomplete horizon')
    total=fsum(indexed[t]['solar_power_w']/1000 for t in day)
    if not isclose(total,baseline,abs_tol=.005): raise ValueError('hourly baseline mismatch')
    if total==0 and candidate!=0: raise ValueError('no daylight shape')
    factor=candidate/total if total else 1
    for t in day:
        indexed[t]['solar_power_w']*=factor
        if not valid(indexed[t]['solar_power_w']): raise ValueError('invalid projected hour')
    return dict(shadow_only=True,hourly=out,calendar_kwh=fsum(indexed[t]['solar_power_w']/1000 for t in day),rolling_kwh=fsum(indexed[t]['solar_power_w']/1000 for t in rolling))
