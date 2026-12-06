"""Detached 24h energy balance; no HA imports, publication or controls."""
from datetime import timedelta, timezone
from math import sqrt, fsum, isclose
from .engine import valid, stamp
from .hourly_shadow import project


def simulate(rows, start, battery, solar_limit_w):
    start = stamp(start).astimezone(timezone.utc)
    end = start + timedelta(hours=24)
    if not valid(solar_limit_w) or solar_limit_w == 0:
        raise ValueError('solar limit required')
    indexed = {}
    for r in rows:
        t = stamp(r['time']).astimezone(timezone.utc)
        if t in indexed or t.minute or t.second or t.microsecond:
            raise ValueError('invalid interval')
        indexed[t] = r
    if battery is None:  # explicitly declared battery-free installation
        cap = stored = reserve = ceiling = charge = discharge = 0
        eff = 1
    else:
        keys = ('capacity_kwh','soc_percent','minimum_soc_percent','maximum_soc_percent','max_charge_power_w','max_discharge_power_w','round_trip_efficiency')
        cap,soc,low,high,charge,discharge,rt = (battery[k] for k in keys)
        if not all(valid(x) for x in (cap,soc,low,high,charge,discharge,rt)) or not (cap>0 and 0<=low<=high<=100 and soc<=100 and 0<rt<=1):
            raise ValueError('invalid battery evidence')
        stored, reserve, ceiling = (cap*x/100 for x in (soc,low,high))
        eff = sqrt(rt)
    initial = stored
    t = start.replace(minute=0,second=0,microsecond=0)
    timeline = []
    while t < end:
        r = indexed[t]
        solar,home,extra = (r[k] for k in ('solar_power_w','house_power_w','scheduled_load_w'))
        if not all(valid(x) for x in (solar,home,extra)) or solar>solar_limit_w:
            raise ValueError('invalid power or physical limit')
        h = (min(t+timedelta(hours=1),end)-max(t,start)).total_seconds()/3600
        s,d = solar*h/1000,(home+extra)*h/1000
        if not valid(s) or not valid(d): raise ValueError('invalid energy')
        net = s-d
        c = min(max(net,0),charge*h/1000,max(ceiling-stored,0)/eff)
        b = min(max(-net,0),discharge*h/1000,max(stored-reserve,0)*eff)
        stored += c*eff-b/eff
        export,imp = max(net-c,0),max(-net-b,0)
        timeline.append(dict(time=max(t,start).isoformat(),hours=h,solar_kwh=s,home_kwh=home*h/1000,scheduled_kwh=extra*h/1000,charge_kwh=c,discharge_kwh=b,export_kwh=export,import_kwh=imp,stored_kwh=stored,loss_kwh=c*(1-eff)+b*(1/eff-1)))
        t += timedelta(hours=1)
    totals={k:fsum(r[k] for r in timeline) for k in ('solar_kwh','home_kwh','scheduled_kwh','charge_kwh','discharge_kwh','export_kwh','import_kwh','loss_kwh')}
    if not isclose(totals['solar_kwh']+totals['import_kwh']+initial,totals['home_kwh']+totals['scheduled_kwh']+totals['export_kwh']+stored+totals['loss_kwh'],abs_tol=1e-8):
        raise ValueError('energy balance')
    return dict(**totals, flexible_surplus_kwh=totals['export_kwh'],battery_end_percent=stored/cap*100 if cap else None,timeline=timeline)


def compare(rows,target,baseline,candidate,zone,start,battery,solar_limit_w):
    """Fallback to baseline projection on candidate failure; never invent missing inputs."""
    try:
        base=simulate(rows,start,battery,solar_limit_w)
    except (ValueError,KeyError,TypeError,OverflowError):
        return dict(shadow_only=True,status='baseline_unavailable',baseline=None,shadow=None)
    try:
        floor=stamp(start).astimezone(timezone.utc).replace(minute=0,second=0,microsecond=0)
        p=project(rows,target,baseline,candidate,zone,floor.isoformat())
        shadow=simulate(p['hourly'],start,battery,solar_limit_w)
    except (ValueError,KeyError,TypeError,OverflowError):
        return dict(shadow_only=True,status='baseline_fallback',baseline=base,shadow=base)
    return dict(shadow_only=True,status='projected',baseline=base,shadow=shadow)
