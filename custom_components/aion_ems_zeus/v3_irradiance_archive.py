"""Bounded, read-only hourly observations and frozen common-provider comparisons."""
from datetime import timedelta, timezone
from collections import defaultdict
from math import isfinite
from .v3_evidence_inventory import stamp


def observations(samples, entity, now):
    buckets = defaultdict(dict)
    for row in samples:
        try:
            t = stamp(row[1]); v = row[2]
            if not entity or row[0] != entity or t is None or t > now or type(v) not in (int,float) or not isfinite(v) or not 0 <= v <= 1500: continue
            t = t.astimezone(timezone.utc)
            end = t.replace(minute=0,second=0,microsecond=0)+timedelta(hours=1)
            if end <= now: buckets[end][t.minute] = v
        except (IndexError,TypeError,KeyError): continue
    return [dict(entity=entity, end_utc=t.isoformat(), mean_w_m2=sum(v.values())/len(v), minutes=len(v)) for t,v in sorted(buckets.items()) if len(v)>=55]


def retain(old, new, now):
    # First completed observation/pair wins; never rewrite historical evidence.
    rows = {}
    for row in [*old,*new]:
        try:
            t=stamp(row['end_utc']); entity=row['entity']
            if t is None or not now-timedelta(days=90)<=t<=now: continue
            rows.setdefault((entity,t),row)
        except (KeyError,TypeError): continue
    return [v for k,v in sorted(rows.items(),key=lambda x:x[0][1])][-2160:]
