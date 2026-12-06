"""Read-only native-shaped mapping snapshot. No automatic finalization."""
from math import isfinite

from .measurement_provenance import Mapping, Finalization
from .ha_recorder import utc
from .configuration_error import ShadowConfigurationError
from .recorder_ingest import ENERGY_UNITS_PER_KWH


def pv_reading_issue(state):
    """Classify availability independently of the mapping and authority checks."""
    if state is None or state.state in ('unknown', 'unavailable'):
        return 'shadow_pv_unavailable'
    if isinstance(state.state, bool):
        return 'shadow_pv_invalid_reading'
    try:
        value = float(state.state)
    except (TypeError, ValueError, OverflowError):
        return 'shadow_pv_invalid_reading'
    return None if isfinite(value) and value >= 0 else 'shadow_pv_invalid_reading'


def snapshot(core, site, revision, *, verified_pv_source):
    """Call on HA event loop. Revision and PV attestation must be external."""
    mappings = core.energy_mapping.mappings
    source = mappings.get('solar_energy_total')
    devices = core.registry.data.get('devices', [])
    if not site or not revision or not isinstance(source, str) or not source.startswith('sensor.') or source != verified_pv_source:
        raise ShadowConfigurationError('shadow_pv_mapping_missing', 'unverified cumulative PV source')
    if any(not isinstance(d, dict) or d.get('hybrid_inverter') for d in devices):
        raise ShadowConfigurationError('shadow_hybrid_unverified', 'hybrid or ambiguous registry requires separate verification')
    if any(v == source for k,v in mappings.items() if k != 'solar_energy_total'):
        raise ShadowConfigurationError('shadow_pv_mapping_ambiguous', 'ambiguous source roles')
    state = core.hass.states.get(source)
    if issue := pv_reading_issue(state):
        raise ShadowConfigurationError(issue, 'PV source must have a finite, nonnegative energy reading')
    a = state.attributes
    if (a.get('device_class'), a.get('state_class')) != ('energy', 'total_increasing'):
        raise ShadowConfigurationError('shadow_pv_sensor_class', 'PV source must be total_increasing energy')
    if a.get('unit_of_measurement') not in ENERGY_UNITS_PER_KWH:
        raise ShadowConfigurationError('shadow_pv_sensor_unit', 'PV source unit must be Wh, kWh or MWh')
    return Mapping(site,source,revision,'energy','total_increasing','solar_production')


def finalization_from_evidence(mapping, fingerprint, evidence, observed):
    """Never infer finalization from elapsed time or Recorder row count."""
    if not isinstance(evidence, Finalization) or (evidence.site,evidence.source,evidence.revision,evidence.fingerprint) != (mapping.site,mapping.source,mapping.revision,fingerprint):
        raise ValueError('missing or mismatched independent evidence')
    if not utc(evidence.through) <= utc(evidence.issued) <= utc(observed):
        raise ValueError('invalid evidence chronology')
    return evidence
