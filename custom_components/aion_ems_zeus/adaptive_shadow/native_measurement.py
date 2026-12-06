"""Detached Recorder ingestion; independent finalization is mandatory."""
from .engine import Engine
from .measurement_provenance import collect
from .ha_recorder import utc
from .rolling_actual import rolling_event


def ingest(view, hass, mapping_provider, finalization_provider, start, end,
           observed, *, metadata, statistics):
    # Read outside the write guard: unavailable Recorder data must not quarantine.
    fingerprint, revision, rows, mapping, evidence = collect(
        hass, view.provider, mapping_provider, finalization_provider,
        start, end, observed, metadata=metadata, statistics=statistics, include_evidence=True)
    now = utc(observed).isoformat()
    s, e = utc(start).isoformat(), utc(end).isoformat()
    # Pin the exact collected configuration inside the existing write guard.
    # Never re-sign old measurements under a newly configured installation.
    if Engine(view.provider()).key != fingerprint:
        return 'deferred'
    # A plain callback cannot serialize revocation with commit. Fail closed.
    commit_guard = getattr(finalization_provider, 'commit_guard', None)
    if not callable(commit_guard):
        raise ValueError('finalization provider lacks commit guard')
    with view.pipeline.guard() as (pipeline, config):
        if config.key != fingerprint or config.config.get('mapping_revision') != revision:
            raise ValueError('measurement configuration changed')
        event, signature = rolling_event(config.config, s, e, now, rows, pipeline.key(config))
        with commit_guard(mapping, fingerprint, evidence):
            if mapping_provider() != mapping:
                raise ValueError('measurement mapping changed')
            result = pipeline.mature(event, signature, now)
        if result == 'duplicate':
            return result
    return 'accepted'
