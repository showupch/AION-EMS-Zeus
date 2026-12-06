"""Offline native battery projection; explicit 24 elapsed-hour horizon."""
from datetime import timedelta, timezone
from math import sqrt, fsum, isclose
from .engine import stamp, valid
from .energy_shadow import simulate
from .reference.battery_projection import battery_projection_step
from .atomic_pipeline import AtomicPipeline
from .protected_pipeline import ProtectedPipeline
from pathlib import Path


def native_simulate(rows, start, battery, solar_limit_w):
    if battery is None:
        return simulate(rows,start,None,solar_limit_w)
    # Native helper has no configurable ceiling or scheduled load policy.
    if battery['maximum_soc_percent'] != 100:
        raise ValueError('native ceiling must be 100')
    if any(r['scheduled_load_w'] != 0 for r in rows):
        raise ValueError('native analytics excludes scheduled load')
    # Reuse interval validation, not its battery calculation.
    base=simulate(rows,start,None,solar_limit_w)
    cap,soc,reserve,charge,discharge,rt=(battery[k] for k in ('capacity_kwh','soc_percent','minimum_soc_percent','max_charge_power_w','max_discharge_power_w','round_trip_efficiency'))
    if not all(valid(v) for v in (cap,soc,reserve,charge,discharge,rt)) or not (cap>0 and soc<=100 and reserve<=100 and 0<rt<=1):
        raise ValueError('invalid native battery inputs')
    initial=cap*soc/100; eff=sqrt(rt); timeline=[]
    for row in base['timeline']:
        r=dict(row); h=r['hours']; net=(r['solar_kwh']-r['home_kwh'])*1000/h
        soc,c,d=battery_projection_step(soc,net,h,cap,reserve,charge,discharge,eff,eff)
        c*=h/1000; d*=h/1000
        r.update(charge_kwh=c,discharge_kwh=d,stored_kwh=cap*soc/100,export_kwh=max(net*h/1000-c,0),import_kwh=max(-net*h/1000-d,0),loss_kwh=c*(1-eff)+d*(1/eff-1))
        timeline.append(r)
    totals={k:fsum(r[k] for r in timeline) for k in ('solar_kwh','home_kwh','scheduled_kwh','charge_kwh','discharge_kwh','export_kwh','import_kwh','loss_kwh')}
    if not isclose(totals['solar_kwh']+totals['import_kwh']+initial,totals['home_kwh']+totals['export_kwh']+cap*soc/100+totals['loss_kwh'],abs_tol=1e-8):
        raise ValueError('energy imbalance')
    return dict(**totals,flexible_surplus_kwh=totals['export_kwh'],battery_end_percent=soc,timeline=timeline)

class NativeAtomic(AtomicPipeline):
    simulate=staticmethod(native_simulate)

class NativeProtected(ProtectedPipeline):
    simulate=staticmethod(native_simulate)
    inner_class=NativeAtomic
    def __init__(self,root,provider,keys):
        super().__init__(Path(root)/'native-982',provider,keys)
