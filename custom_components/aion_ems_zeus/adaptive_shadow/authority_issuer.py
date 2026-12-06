"""Authority-side signing boundary; never derives finality from Recorder.
Deploy with an independently trusted evidence provider and protected key.
"""
import hashlib
import hmac
from datetime import datetime, timezone
from .signed_finalization import payload
from .measurement_provenance import Mapping, Finalization
from .ha_recorder import utc


class AuthorityIssuer:
    def __init__(self, key, evidence_provider):
        if not isinstance(key, bytes) or len(key) < 32 or not callable(evidence_provider):
            raise ValueError('independent authority required')
        self._key = key
        self._evidence = evidence_provider

    def __call__(self, mapping, fingerprint):
        if not isinstance(mapping, Mapping) or not all((mapping.site, mapping.source, mapping.revision, fingerprint)) or (mapping.device_class, mapping.state_class, mapping.role) != ('energy', 'total_increasing', 'solar_production'):
            raise ValueError('unverified mapping')
        f = self._evidence(mapping, fingerprint)
        if not isinstance(f, Finalization) or (f.site, f.source, f.revision, f.fingerprint) != (mapping.site, mapping.source, mapping.revision, fingerprint):
            raise ValueError('independent evidence unavailable or mismatched')
        if not utc(f.through) <= utc(f.issued) <= datetime.now(timezone.utc):
            raise ValueError('invalid authority chronology')
        return f, hmac.new(self._key, payload(f), hashlib.sha256).hexdigest()
