"""Dormant collection boundary. Providers must be independently trusted; no HA writes."""
from dataclasses import dataclass
from .engine import Engine
from .ha_recorder import utc, query_window

@dataclass(frozen=True)
class Mapping:
    site: str
    source: str
    revision: str
    device_class: str
    state_class: str
    role: str

@dataclass(frozen=True)
class Finalization:
    site: str
    source: str
    revision: str
    fingerprint: str
    through: object
    issued: object


def collect(hass, config_provider, mapping_provider, finalization_provider,
            start, end, observed, *, metadata, statistics, include_evidence=False):
    """Return detached evidence only; caller must recheck fingerprint at commit."""
    c = Engine(config_provider())
    m = mapping_provider()
    if not isinstance(m, Mapping) or not m.revision or (m.site,m.source) != (c.config['site'],c.config['actual_source']) or (m.device_class,m.state_class,m.role) != ('energy','total_increasing','solar_production'):
        raise ValueError('unverified solar mapping')
    f = finalization_provider(m, c.key)
    if not isinstance(f, Finalization) or (f.site,f.source,f.revision,f.fingerprint) != (m.site,m.source,m.revision,c.key):
        raise ValueError('unverified finalization provenance')
    e,n,t,i = map(utc,(end,observed,f.through,f.issued))
    if not e <= t <= i <= n:
        raise ValueError('invalid finalization chronology')
    rows = query_window(hass,m.source,start,end,observed,f.through,metadata=metadata,statistics=statistics)
    if Engine(config_provider()).key != c.key or mapping_provider() != m:
        raise ValueError('configuration or mapping changed during collection')
    if finalization_provider(m, c.key) != f:
        raise ValueError('finalization changed during collection')
    if include_evidence:
        return c.key, m.revision, rows, m, f
    return c.key, m.revision, rows
