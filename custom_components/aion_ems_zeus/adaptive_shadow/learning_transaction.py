"""Detached cooperative configuration/write gate; not a native HA lock."""
from threading import Lock
from copy import deepcopy
from .engine import Engine
from .continuity import verify_history
from .ha_recorder import utc
from .rolling_actual import rolling_event, interval_event

class LearningTransaction:
    def __init__(self, config, mapping):
        self._lock = Lock()
        self._revision = 0
        self._config = Engine(config).config
        self._mapping = mapping

    def snapshot(self):
        with self._lock:
            return self._revision, deepcopy(self._config), self._mapping

    def replace(self, config, mapping):
        config = Engine(config).config
        with self._lock:
            self._config, self._mapping = config, mapping
            self._revision += 1

    def mature(self, revision, fingerprint, mapping, history, start, end, now, rows, pipeline_factory):
        """Factory must construct the protected pipeline with the supplied pinned provider.
        All configuration writers must cooperate; rolling evidence is not daily training.
        """
        with self._lock:
            config = deepcopy(self._config)
            if revision != self._revision or fingerprint != Engine(config).key or mapping != self._mapping:
                raise ValueError('stale configuration')
            if (mapping.site, mapping.source) != (config['site'], config['actual_source']) or (mapping.device_class,mapping.state_class,mapping.role) != ('energy','total_increasing','solar_production') or not mapping.revision:
                raise ValueError('invalid mapping')
            verify_history(tuple(history), mapping, fingerprint, start, end)
            s,e,n = (utc(x).isoformat() for x in (start,end,now))
            rows = deepcopy(list(rows))
            # Validate before entering protected persistence (avoid quarantine for bad input).
            rolling_event(config,s,e,n,rows,b'\x00'*32)
            pipeline = pipeline_factory(lambda: deepcopy(config))
            return pipeline.mature_intervals(s,e,n,rows)

    def ingest_daily(self, revision, fingerprint, mapping, history, start, end, now, rows, finalization, pipeline_factory):
        """Commit a finalized local calendar day; only cooperating writers are locked."""
        from datetime import timedelta
        from .measurement_provenance import Mapping, Finalization
        from .hardened import sign
        with self._lock:
            config = deepcopy(self._config)
            c = Engine(config)
            if revision != self._revision or fingerprint != c.key or mapping != self._mapping:
                raise ValueError('stale configuration')
            if not isinstance(mapping, Mapping) or not mapping.revision or (mapping.site, mapping.source, mapping.device_class, mapping.state_class, mapping.role) != (config['site'], config['actual_source'], 'energy', 'total_increasing', 'solar_production'):
                raise ValueError('invalid mapping')
            s,e,n = map(utc,(start,end,now))
            a,b = s.astimezone(c.zone),e.astimezone(c.zone)
            if any((a.hour,a.minute,a.second,a.microsecond,b.hour,b.minute,b.second,b.microsecond)) or b.date()!=a.date()+timedelta(days=1):
                raise ValueError('not a local calendar day')
            if not isinstance(finalization, Finalization) or (finalization.site,finalization.source,finalization.revision,finalization.fingerprint)!=(mapping.site,mapping.source,mapping.revision,fingerprint) or not e<=utc(finalization.through)<=utc(finalization.issued)<=n:
                raise ValueError('invalid finalization')
            verify_history(tuple(history),mapping,fingerprint,s,e)
            if e-s not in (timedelta(hours=23),timedelta(hours=24),timedelta(hours=25)):
                raise ValueError('unsupported local day duration')
            rolling,_ = interval_event(config,s.isoformat(),e.isoformat(),n.isoformat(),deepcopy(list(rows)),b'\x00'*32,duration=e-s)
            event=dict(kind='actual',day=a.date().isoformat(),at=n.isoformat(),measured=max(utc(rolling['available']),utc(finalization.issued)).isoformat(),actual=rolling['actual'],source=mapping.source,final=True)
            pipeline=pipeline_factory(lambda: deepcopy(config))
            return pipeline.ingest(event,sign(config,event,pipeline.key(c)))
