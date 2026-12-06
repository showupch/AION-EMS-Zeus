"""Offline adapter for detached .748 summaries; never writes HA state.
Daily statistics are source-labelled, not independently authenticated.
"""
from copy import deepcopy
from datetime import timedelta, timezone, datetime
from .engine import Engine, stamp, valid
from .hardened import sign
from .reference.forecast_v2_guard import inspect_v2_reference
from .reference.battery_projection import battery_projection_step

METHOD = 'home_assistant_energy_source_set_statistics'

def forecast_inputs(summary, config, now, battery, solar_limit_w):
    c = Engine(config)
    s = deepcopy(summary)
    t = stamp(now)
    target = (t.astimezone(c.zone).date()+timedelta(days=1)).isoformat()
    ref, diagnostic = inspect_v2_reference(s,target,t)
    if ref is None: raise ValueError(diagnostic['reason'])
    rows = []
    for r in s['planning_hourly']:
        if r['forecast_engine_mode'] != 'v2': raise ValueError('mixed model')
        if not all(valid(r[k]) for k in ('solar_power_w','house_power_w')): raise ValueError('missing power')
        # Original analytics net power excludes additional scheduled loads.
        rows.append(dict(time=r['time'],solar_power_w=r['solar_power_w'],house_power_w=r['house_power_w'],scheduled_load_w=0))
    return s,rows,ref['forecast_v2_generated_at'],now,deepcopy(battery),solar_limit_w

def daily_event(analytics, config, day, now, key):
    c=Engine(config); t=stamp(now); d=datetime.fromisoformat(day).date()
    if day!=d.isoformat() or d>=t.astimezone(c.zone).date(): raise ValueError('not completed')
    rows=[r for r in analytics['chart_history']['total'] if r.get('date')==day]
    if len(rows)!=1: raise ValueError('missing or duplicate actual')
    r=rows[0]
    if r.get('solar_energy_kwh_method')!=METHOD or r.get('solar_energy_kwh_source')!=c.config['actual_source'] or not valid(r.get('solar_energy_kwh')): raise ValueError('unverified actual')
    # Observation time, not an invented historical measurement timestamp.
    e=dict(kind='actual',day=day,at=now,measured=now,actual=r['solar_energy_kwh'],source=c.config['actual_source'],final=True)
    return e,sign(c.config,e,key)

def native_battery_step(soc,net_w,hours,capacity,reserve,charge,discharge,charge_eff,discharge_eff):
    if not all(valid(x) for x in (soc,hours,capacity,reserve,charge,discharge,charge_eff,discharge_eff)) or not (capacity>0 and soc<=100 and reserve<=100 and 0<charge_eff<=1 and 0<discharge_eff<=1 and hours<=1): raise ValueError('battery parameters')
    if not isinstance(net_w,(float,int)) or isinstance(net_w,bool) or not __import__('math').isfinite(net_w): raise ValueError('net power')
    return battery_projection_step(soc,net_w,hours,capacity,reserve,charge,discharge,charge_eff,discharge_eff)
