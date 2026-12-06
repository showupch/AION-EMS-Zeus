"""Detached finalization mailbox. Never infer finality from Recorder availability."""
from threading import Lock
from contextlib import contextmanager
from .measurement_provenance import Finalization, Mapping
from .ha_recorder import utc

class FinalizationMailbox:
    def __init__(self):
        self._lock = Lock()
        self._evidence = None

    def revoke(self):
        with self._lock:
            self._evidence = None

    def publish(self, evidence, observed):
        """Only an independently trusted finalization producer may call this."""
        with self._lock:
            old = self._evidence
            self._evidence = None
            if not isinstance(evidence, Finalization):
                raise ValueError('missing finalization')
            t, i, n = map(utc, (evidence.through, evidence.issued, observed))
            if not t <= i <= n:
                raise ValueError('invalid finalization chronology')
            if old is not None and (old.site,old.source,old.revision,old.fingerprint) == (evidence.site,evidence.source,evidence.revision,evidence.fingerprint) and (t < utc(old.through) or i < utc(old.issued)):
                raise ValueError('regressing finalization')
            self._evidence = Finalization(evidence.site,evidence.source,evidence.revision,evidence.fingerprint,t,i)

    def __call__(self, mapping, fingerprint):
        with self._lock:
            f = self._evidence
            if not isinstance(mapping, Mapping) or f is None or (f.site,f.source,f.revision,f.fingerprint) != (mapping.site,mapping.source,mapping.revision,fingerprint):
                raise ValueError('no matching independent finalization')
            return f

    @contextmanager
    def commit_guard(self, mapping, fingerprint, expected):
        """Serialize revocation/publication with the SQLite commit."""
        with self._lock:
            f = self._evidence
            if f is None or f != expected or (f.site,f.source,f.revision,f.fingerprint) != (mapping.site,mapping.source,mapping.revision,fingerprint):
                raise ValueError('finalization revoked or changed')
            yield
