"""Strict detached Recorder hourly response adapter; no HA calls or writes."""
from datetime import timedelta, timezone
from .engine import stamp, valid

HOUR = timedelta(hours=1)
ENERGY_UNITS_PER_KWH = {'Wh': 1000, 'kWh': 1, 'MWh': .001}

def hourly_intervals(response, source, start, end, observed, *, unit, finalized_through):
    s,e,n,f = (stamp(x).astimezone(timezone.utc) for x in (start,end,observed,finalized_through))
    if not source or unit not in ENERGY_UNITS_PER_KWH or e-s != 24*HOUR or not e<=f<=n:
        raise ValueError('unverified window or unit')
    if any((s.minute,s.second,s.microsecond)):
        raise ValueError('unaligned window')
    rows=response.get('statistics',response).get(source)
    if not isinstance(rows,list) or len(rows)!=24:
        raise ValueError('missing or extra buckets')
    indexed={}
    for row in rows:
        a,b=(stamp(row[k]).astimezone(timezone.utc) for k in ('start','end'))
        v=row.get('change')
        if not s<=a<b<=e or b-a!=HOUR or (a-s)%HOUR or a in indexed or not valid(v):
            raise ValueError('invalid bucket')
        energy = v / ENERGY_UNITS_PER_KWH[unit]
        if not valid(energy):
            raise ValueError('invalid normalized energy')
        indexed[a]=dict(start=a.isoformat(),end=b.isoformat(),available=n.isoformat(),source=source,final=True,energy_kwh=energy)
    return [indexed[s+i*HOUR] for i in range(24)]
