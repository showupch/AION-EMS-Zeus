"""Detached read-only policy snapshot; no defaults or dispatch."""
import hashlib
import json
from copy import deepcopy
from .engine import valid


def snapshot(registry, *, battery_present, soc=None, _allow_variable=False):
    if type(battery_present) is not bool:
        raise ValueError('battery presence unverified')
    home = deepcopy(registry['home_settings'])
    tariff = deepcopy(registry['sources']['tariffs'])
    battery = None
    if battery_present:
        p = home['battery_profile']
        capacity = p.get('capacity_kwh', p.get('usable_capacity_kwh', home.get('battery_capacity_kwh')))
        battery = dict(capacity_kwh=capacity, soc_percent=soc, maximum_soc_percent=p.get('maximum_soc_percent',100))
        for k in ('minimum_soc_percent','max_charge_power_w','max_discharge_power_w','round_trip_efficiency'):
            battery[k] = p[k]
        if not all(valid(v) for v in battery.values()) or not (capacity >= 1 and soc <= 100 and battery['minimum_soc_percent'] <= 90 and battery['maximum_soc_percent'] == 100 and .5 <= battery['round_trip_efficiency'] <= 1 and battery['max_charge_power_w'] >= 100 and battery['max_discharge_power_w'] >= 100):
            raise ValueError('unsupported native battery policy')
    elif home.get('battery_profile') or home.get('battery_capacity_kwh'):
        raise ValueError('conflicting battery presence')
    if type(tariff.get('enabled')) is not bool:
        raise ValueError('tariff status unverified')
    if tariff['enabled']:
        if not _allow_variable and (tariff.get('tariff_mode','fixed') != 'fixed' or tariff.get('configured_tariff_mode','fixed') != 'fixed' or tariff.get('tou_periods') or tariff.get('configured_tou_periods')):
            raise ValueError('non-fixed tariff requires native pricing adapter')
        if not all(valid(tariff.get(k)) for k in ('import_tariff','export_tariff','standing_charge')):
            raise ValueError('invalid tariff rates')
        if not isinstance(tariff.get('currency'),str) or not tariff['currency'].strip():
            raise ValueError('missing currency')
    raw = json.dumps({'home':home,'sources':registry['sources'],'battery_present':battery_present},sort_keys=True,allow_nan=False,separators=(',',':'))
    return {'battery':battery,'tariff':tariff,'fingerprint':hashlib.sha256(raw.encode()).hexdigest(),'shadow_only':True}


def require_unchanged(before, after):
    if before['fingerprint'] != after['fingerprint']:
        raise ValueError('energy policy changed')
