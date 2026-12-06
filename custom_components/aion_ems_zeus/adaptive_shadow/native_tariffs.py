"""Read-only native tariff snapshot. No dispatch or fallback pricing."""
from datetime import datetime, timedelta
from math import isfinite
from zoneinfo import ZoneInfo
from .native_policy import snapshot
from .tariff_window import utc


def rate(v):
    if type(v) not in (int, float) or not isfinite(v):
        raise ValueError('invalid rate')
    return v


def stamp(v):
    return utc(datetime.fromisoformat(v))


def minute(v):
    if not isinstance(v, str) or len(v) != 5 or v[2] != ':':
        raise ValueError('invalid schedule time')
    h,m = map(int,v.split(':'))
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError('invalid schedule time')
    return h*60+m


def capture(registry, *, battery_present, soc=None, start, end, decision, timezone_name, max_age=None):
    start,end,decision = map(utc,(start,end,decision))
    hour=timedelta(hours=1)
    if end <= start or (end-start)%hour or start.minute or start.second or start.microsecond or end-start > timedelta(days=7):
        raise ValueError('invalid window')
    zone=ZoneInfo(timezone_name)
    policy=snapshot(registry,battery_present=battery_present,soc=soc,_allow_variable=True)
    t=policy['tariff']; mode=t.get('tariff_mode','fixed'); rows=[]
    if not t['enabled']:
        raise ValueError('tariffs disabled')
    export=rate(t['export_tariff'])
    if mode == 'time_of_use':
        if stamp(t['saved_at']) > decision: raise ValueError('future schedule')
        schedule=[None]*1440
        for p in t['tou_periods']:
            a,b=minute(p['start']),minute(p['end']); r=rate(p['import_tariff'])
            if a==b or r<0: raise ValueError('invalid period')
            for i in range((b-a)%1440):
                j=(a+i)%1440
                if schedule[j] is not None: raise ValueError('overlap')
                schedule[j]=r
        if None in schedule: raise ValueError('incomplete schedule')
    elif mode == 'dynamic':
        received=stamp(t['dynamic_received_at'])
        if not isinstance(max_age,timedelta) or max_age<=timedelta(0) or not received<=decision<received+max_age:
            raise ValueError('unverified freshness')
        if not isinstance(t.get('dynamic_source'),str) or not t['dynamic_source'].strip(): raise ValueError('missing source')
        slots=sorted((stamp(p['start']),stamp(p['end']),rate(p['price_per_kwh'])) for p in t['dynamic_prices'])
        if any(b<=a for a,b,r in slots) or any(x[1]>y[0] for x,y in zip(slots,slots[1:])): raise ValueError('invalid slots')
    elif mode != 'fixed': raise ValueError('unsupported mode')
    cursor=start
    while cursor<end:
        stop=cursor+hour
        if mode=='time_of_use':
            rates={schedule[(cursor+timedelta(minutes=i)).astimezone(zone).hour*60+(cursor+timedelta(minutes=i)).astimezone(zone).minute] for i in range(60)}
            if len(rates)!=1: raise ValueError('subhour tariff change unsupported')
            imp=rates.pop()
        elif mode=='dynamic':
            matches=[r for a,b,r in slots if a<=cursor and b>=stop]
            if len(matches)!=1: raise ValueError('missing full-hour price')
            imp=matches[0]
        else: imp=rate(t['import_tariff'])
        exp=imp-rate(t['export_depreciation']) if mode=='dynamic' and t.get('export_depreciation') is not None else export
        rows.append((cursor,stop,imp,exp)); cursor=stop
    return {'policy':policy,'rows':tuple(rows),'timezone':timezone_name,'start':start,'end':end}


def require_consistent(before, after):
    if before != after: raise ValueError('tariff or policy snapshot changed')
