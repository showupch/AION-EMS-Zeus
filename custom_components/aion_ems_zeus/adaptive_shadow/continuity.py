"""Offline evidence gate; does not attest history or write learning state."""
from dataclasses import dataclass
from .ha_recorder import utc
from .engine import Engine
from .measurement_provenance import Mapping

@dataclass(frozen=True)
class MappingInterval:
    mapping: Mapping
    fingerprint: str
    start: object
    end: object


def verify_history(history, mapping, fingerprint, start, end):
    s,e=utc(start),utc(end)
    if s>=e or not history:
        raise ValueError('missing historical coverage')
    cursor=s
    for item in history:
        if not isinstance(item, MappingInterval) or item.mapping!=mapping or item.fingerprint!=fingerprint:
            raise ValueError('historical mapping mismatch')
        a,b=utc(item.start),utc(item.end)
        if a!=cursor or not a<b<=e:
            raise ValueError('historical gap or overlap')
        cursor=b
    if cursor!=e:
        raise ValueError('incomplete historical coverage')


def verify_before_commit(config_provider, mapping_provider, history_provider,
                         mapping, fingerprint, start, end):
    """Recheck detached evidence immediately before a future transactional write.

    Caller must serialize configuration updates with the write; this is not a lock.
    """
    if Engine(config_provider()).key!=fingerprint or mapping_provider()!=mapping:
        raise ValueError('stale configuration or mapping')
    verify_history(history_provider(),mapping,fingerprint,start,end)
    if Engine(config_provider()).key!=fingerprint or mapping_provider()!=mapping:
        raise ValueError('configuration changed during history check')
