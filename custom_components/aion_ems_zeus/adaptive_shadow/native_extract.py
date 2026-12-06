"""Explicit per-entry experimental configuration; never infer PV attestation."""
from collections.abc import Mapping
from .unified import digest

KEY = 'adaptive_shadow_config'

def refresh_entry(provider, core, entry):
    """Event-loop boundary. Missing or changed configuration revokes old data."""
    provider.invalidate()
    options = entry.options
    if not isinstance(options, Mapping):
        raise ValueError('invalid entry options')
    cfg = options.get(KEY)
    if not isinstance(cfg, Mapping) or cfg.get('enabled') is not True:
        return False
    if cfg.get('entry_id') != entry.entry_id:
        raise ValueError('configuration belongs to another entry')
    if cfg.get('pv_source_verified') is not True:
        raise ValueError('PV attestation required')
    source = cfg['pv_source']
    arrays = cfg['arrays']
    model = cfg['model']
    revision = digest(dict(entry_id=entry.entry_id, arrays=arrays, source=source,
                           model=model, mappings=dict(core.energy_mapping.mappings),
                           timezone=core.hass.config.time_zone))
    provider.refresh(core, arrays=arrays, revision=revision,
                     verified_pv_source=source, model=model)
    return True
