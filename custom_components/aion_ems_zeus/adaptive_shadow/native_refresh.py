"""Detached, opt-in refresh; never publish candidate to official sensor."""
from copy import deepcopy
from datetime import datetime, timezone
from .native_config import NativeConfig
from .native_extract import refresh_entry, KEY
from .native_policy import snapshot
from .engine import Engine, valid

async def refresh(registry, core, entry, summary):
    runtime = registry.active(entry.entry_id)
    if runtime is None:
        return None
    try:
        provider = NativeConfig(entry.entry_id)
        if not refresh_entry(provider, core, entry):
            return None
        if Engine(provider()).key != Engine(runtime.view.provider()).key:
            return None
        cfg = entry.options[KEY]
        present = cfg.get('battery_present')
        limit = cfg.get('solar_limit_w')
        if not valid(limit) or not limit:
            return None
        soc = None
        if present is True:
            state = core.hass.states.get(core.energy_mapping.mappings['battery_soc'])
            if state.attributes.get('unit_of_measurement') != '%':
                return None
            soc = float(state.state)
        policy = snapshot(core.registry.data, battery_present=present, soc=soc)
        result = await runtime.evaluate(deepcopy(summary), datetime.now(timezone.utc).isoformat(), policy['battery'], limit)
        if registry.active(entry.entry_id) is not runtime:
            return None
        if not refresh_entry(provider, core, entry) or Engine(provider()).key != Engine(runtime.view.provider()).key:
            return None
        return result
    except Exception:
        return None
