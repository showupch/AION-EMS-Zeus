"""Detached, fail-closed configuration handoff from the HA event loop."""
from threading import Lock
from copy import deepcopy
from .engine import Engine, valid
from .configuration_error import ShadowConfigurationError
from .native_mapping import snapshot
from .unified import digest

class NativeConfig:
    def __init__(self, entry_id):
        if not isinstance(entry_id, str) or not entry_id.strip():
            raise ValueError('missing entry identity')
        self._site = digest(entry_id)
        self._lock = Lock()
        self._config = None

    def invalidate(self):
        with self._lock:
            self._config = None

    def refresh(self, core, *, arrays, revision, verified_pv_source, model):
        """Event-loop only; geometry and source attestation must be explicit."""
        self.invalidate()
        mapping = snapshot(core, self._site, revision, verified_pv_source=verified_pv_source)
        if not isinstance(arrays, (list, tuple)) or not arrays:
            raise ShadowConfigurationError('shadow_geometry_missing', 'missing array geometry')
        geometry = []
        for a in arrays:
            cap, az, tilt = (a[k] for k in ('capacity_kwp','azimuth_deg','tilt_deg'))
            if not all(valid(v) for v in (cap,az,tilt)) or not (cap > 0 and az < 360 and tilt <= 90):
                raise ShadowConfigurationError('shadow_geometry_invalid', 'invalid array geometry')
            geometry.append(dict(capacity_kwp=cap,azimuth_deg=az,tilt_deg=tilt))
        if not isinstance(model,str) or not model.strip():
            raise ShadowConfigurationError('shadow_model_invalid', 'missing model identity')
        cfg = Engine(dict(site=self._site, capacity=sum(a['capacity_kwp'] for a in geometry), geometry=geometry,
                          sensors=dict(core.energy_mapping.mappings), model=model, timezone=core.hass.config.time_zone,
                          actual_source=mapping.source, mapping_revision=revision)).config
        with self._lock:
            self._config = cfg

    def __call__(self):
        with self._lock:
            if self._config is None:
                raise ValueError('native configuration unavailable')
            return deepcopy(self._config)
