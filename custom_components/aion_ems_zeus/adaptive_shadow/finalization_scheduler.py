"""One scheduling tick using an independently supplied finalization watermark.
No Recorder availability or elapsed-time inference; no native timer registration.
"""
from datetime import timedelta
from .ha_recorder import utc
from .measurement_provenance import Finalization


async def schedule_finalized_window(runtime, mapping_provider, finalization_provider,
                                    observed, *, metadata, statistics):
    if not runtime.enabled:
        return 'disabled'
    try:
        from .engine import Engine
        config = Engine(runtime.view.provider())
        mapping = mapping_provider()
        evidence = finalization_provider(mapping, config.key)
        if not isinstance(evidence, Finalization) or (evidence.site, evidence.source, evidence.revision, evidence.fingerprint) != (mapping.site, mapping.source, mapping.revision, config.key):
            return 'deferred'
        through, issued, now = map(utc, (evidence.through, evidence.issued, observed))
        if not through <= issued <= now:
            return 'deferred'
        end = through.replace(minute=0, second=0, microsecond=0)
    except Exception:
        return 'deferred'
    return await runtime.ingest_measurements(mapping_provider, finalization_provider,
        end - timedelta(days=1), end, now, metadata=metadata, statistics=statistics)


class WindowScheduler:
    """One instance per runtime; periodically recheck the latest accepted window."""
    def __init__(self, *, recheck_interval=timedelta(hours=1)):
        if not isinstance(recheck_interval, timedelta) or recheck_interval <= timedelta(0):
            raise ValueError("invalid recheck interval")
        self._recheck_interval = recheck_interval
        self._busy = False
        self._last = None
        self._historical = {}

    async def tick(self, runtime, mapping_provider, finalization_provider, observed, *, metadata, statistics):
        if self._busy:
            return 'busy'
        self._busy = True
        try:
            async def submit(mapping, finalization, start, end, now, **kwargs):
                m = mapping()
                from .engine import Engine
                key = (m.site, m.source, m.revision, Engine(runtime.view.provider()).key)
                # Re-read retained accepted windows before learning new evidence.
                # Scope the scan cache to the authenticated configuration.
                history = getattr(runtime, 'accepted_windows', None)
                if history is not None:
                    snapshot = await history(now.isoformat())
                    if snapshot is None or snapshot[0] != key[-1]:
                        return 'unavailable'
                    windows = snapshot[1]
                    self._historical = {k:v for k,v in self._historical.items()
                                        if k[0] == key and k[1] in windows}
                    for a,b in windows:
                        if b > end or (a,b) == (start,end):
                            continue
                        token = (key,(a,b))
                        checked = self._historical.get(token)
                        if checked is not None and checked <= now < checked + self._recheck_interval:
                            continue
                        if mapping() != m or Engine(runtime.view.provider()).key != key[-1]:
                            return 'deferred'
                        result = await runtime.ingest_measurements(mapping, finalization, a,b,now,**kwargs)
                        if result != 'duplicate':
                            return 'unavailable'
                        self._historical[token] = now
                if (self._last and self._last[0] == key and end == self._last[1]
                        and self._last[2] <= now < self._last[2] + self._recheck_interval):
                    return 'duplicate'
                result = await runtime.ingest_measurements(mapping, finalization, start, end, now, **kwargs)
                if result in ('accepted', 'duplicate'):
                    self._last = (key, end, now)
                return result
            from types import SimpleNamespace
            proxy = SimpleNamespace(enabled=runtime.enabled, view=runtime.view, ingest_measurements=submit)
            return await schedule_finalized_window(proxy, mapping_provider, finalization_provider, observed, metadata=metadata, statistics=statistics)
        finally:
            self._busy = False
