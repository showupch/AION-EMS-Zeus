"""Offline boundary for finalized interval energy, not a live HA recorder adapter."""
from datetime import timedelta, timezone
from math import fsum
from .engine import Engine, stamp, valid
from .hardened import sign

def interval_event(config, start, end, now, intervals, key, *, duration):
    c=Engine(config)
    def utc(t): return stamp(t).astimezone(timezone.utc)
    s,e,n=map(utc,(start,end,now))
    if e-s!=duration or n<e: raise ValueError('horizon')
    cursor=s; values=[]; availability=e
    for row in intervals:
        a,b,t=map(utc,(row['start'],row['end'],row['available']))
        if a!=cursor or not a<b<=e or not b<=t<=n: raise ValueError('interval coverage or availability')
        if row['source']!=c.config['actual_source'] or row['final'] is not True or not valid(row['energy_kwh']): raise ValueError('measurement')
        values.append(row['energy_kwh']); cursor=b; availability=max(availability,t)
    if cursor!=e: raise ValueError('incomplete horizon')
    total=fsum(values)
    if not valid(total): raise ValueError('total')
    event=dict(kind='rolling_actual',start=s.isoformat(),end=e.isoformat(),available=availability.isoformat(),actual=total,source=c.config['actual_source'],final=True)
    return event,sign(c.config,event,key)


def rolling_event(config, start, end, now, intervals, key):
    return interval_event(config,start,end,now,intervals,key,duration=timedelta(hours=24))
