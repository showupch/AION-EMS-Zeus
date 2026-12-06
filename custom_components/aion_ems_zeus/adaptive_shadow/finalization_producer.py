"""Bridge an independently trusted watermark reader to the existing mailbox.
No inference from Recorder rows or elapsed time. Reader must attest finality.
"""
from threading import Lock
from .engine import Engine
from .measurement_provenance import Finalization, Mapping
from .ha_recorder import utc

class FinalizationProducer:
    def __init__(self, mailbox, config_provider, mapping_provider, trusted_reader):
        self.mailbox = mailbox
        self.config_provider = config_provider
        self.mapping_provider = mapping_provider
        self.trusted_reader = trusted_reader
        self._lock = Lock()

    def refresh(self, observed):
        with self._lock:
            try:
                c = Engine(self.config_provider())
                m = self.mapping_provider()
                if not isinstance(m, Mapping) or not m.revision or (m.site,m.source,m.revision) != (c.config['site'],c.config['actual_source'],c.config['mapping_revision']) or (m.device_class,m.state_class,m.role) != ('energy','total_increasing','solar_production'):
                    raise ValueError('unverified mapping')
                f = self.trusted_reader(m, c.key)
                if not isinstance(f, Finalization) or (f.site,f.source,f.revision,f.fingerprint) != (m.site,m.source,m.revision,c.key):
                    raise ValueError('unverified watermark')
                if Engine(self.config_provider()).key != c.key or self.mapping_provider() != m:
                    raise ValueError('configuration changed')
                self.mailbox.publish(f, utc(observed))
                return 'published'
            except Exception:
                self.mailbox.revoke()
                return 'deferred'
