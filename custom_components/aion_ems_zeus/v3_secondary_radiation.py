"""Explicit same-feed fallback; never claim an independent comparison."""
from datetime import datetime, timezone
from math import isfinite

def direct_rows(payload):
    if payload.get('timezone') != 'GMT' or payload.get('utc_offset_seconds') != 0:
        return []
    h = payload.get('hourly', {})
    keys = {'shortwave_radiation':'global_radiation', 'direct_normal_irradiance':'direct_normal_irradiance', 'diffuse_radiation':'diffuse_radiation'}
    times = h.get('time', [])
    if not isinstance(times,list) or any(not isinstance(h.get(k),list) or len(h[k]) != len(times) for k in keys):
        return []
    rows=[]; seen=set()
    for i, stamp in enumerate(times):
        try:
            dt=datetime.fromisoformat(stamp)
            if dt.tzinfo is not None or dt in seen: return []
            seen.add(dt)
        except (ValueError, TypeError): return []
        row={'datetime':dt.replace(tzinfo=timezone.utc).isoformat()}
        for k,v in keys.items():
            x=h[k][i]
            if type(x) in (float,int) and isfinite(x) and x>=0: row[v]=x
        rows.append(row)
    return rows

def fallback_diagnostic(rows, name, details, payload, result):
    if not rows or ''.join(c for c in str(name).lower() if c.isalnum()) != 'openmeteo': return None
    if any(type(r.get('global_radiation')) in (int,float) and isfinite(r['global_radiation']) and r['global_radiation']>=0 for r in rows if isinstance(r,dict)): return None
    if not direct_rows(payload) or result.get('experimental_kwh') is None or result.get('hours') != details.get('expected_hours'): return None
    return {'radiation_source':'open_meteo_direct_api','radiation_fallback':True,'physical_status':'available_same_feed','physical_kwh':result['experimental_kwh'],'radiation_hours':result['hours'],'independent_radiation_comparison':False,'weather_model_run_verified':False,'note':'HA weather has no radiation; physical estimate reuses original direct API forecast. No independent GHI comparison.'}
