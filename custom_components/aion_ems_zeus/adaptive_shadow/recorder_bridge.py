"""Offline bridge for finalized, exact-boundary cumulative energy samples.
No live Recorder calls; upstream must establish source and finalization.
"""
from datetime import timezone
from .engine import stamp, valid
from .rolling_actual import rolling_event
from .native_energy import NativeProtected


def counter_intervals(samples, source, now):
    n=stamp(now).astimezone(timezone.utc)
    previous=None; result=[]
    for row in samples:
        t=stamp(row['time']).astimezone(timezone.utc)
        available=stamp(row['available']).astimezone(timezone.utc)
        value=row['total_kwh']
        if row['source']!=source or row['final'] is not True or not valid(value) or not t<=available<=n:
            raise ValueError('invalid counter evidence')
        if previous is not None:
            pt,pv,pa=previous
            if t<=pt or value<pv: raise ValueError('counter reset or ordering')
            result.append(dict(start=pt.isoformat(),end=t.isoformat(),available=max(pa,available).isoformat(),source=source,final=True,energy_kwh=value-pv))
        previous=t,value,available
    return result


class RecorderProtected(NativeProtected):
    def mature_intervals(self,start,end,now,intervals):
        with self.guard() as (p,c):
            event,sig=rolling_event(c.config,start,end,now,intervals,p.key(c))
            p.mature(event,sig,now)
        return 'accepted'

    def mature_counters(self,start,end,now,samples):
        with self.guard() as (p,c):
            intervals=counter_intervals(samples,c.config['actual_source'],now)
            event,sig=rolling_event(c.config,start,end,now,intervals,p.key(c))
            p.mature(event,sig,now)
        return 'accepted'
