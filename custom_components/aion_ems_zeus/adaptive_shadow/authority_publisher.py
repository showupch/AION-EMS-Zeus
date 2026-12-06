"""Provider-side publisher for independently committed readings and revisions."""

from copy import deepcopy
from datetime import datetime, timezone
from itertools import islice

from .engine import Engine, stamp, valid
from .measurement_provenance import Mapping
from .native_mapping import finalization_from_evidence
from .provider_authority import MAX_CORRECTIONS, correction_message, finalization_message


class AuthorityPublisher:
    """Expose signed responses for one entry. Deploy alongside the source of record."""

    def __init__(self, entry_id, private_key, finalizations, corrections):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        if (not isinstance(entry_id, str) or not entry_id or '\0' in entry_id
                or not isinstance(private_key, Ed25519PrivateKey)
                or not callable(finalizations) or not callable(corrections)):
            raise ValueError('independent publisher requires a key and both evidence sources')
        self.entry_id = entry_id
        self._key = private_key
        self._finalizations = finalizations
        self._corrections = corrections

    def finalization(self, mapping, fingerprint):
        if (not isinstance(mapping, Mapping) or not all((mapping.site, mapping.source, mapping.revision, fingerprint))
                or (mapping.device_class, mapping.state_class, mapping.role)
                != ('energy', 'total_increasing', 'solar_production')):
            raise ValueError('unverified mapping')
        evidence = finalization_from_evidence(
            mapping, fingerprint, self._finalizations(mapping, fingerprint), datetime.now(timezone.utc)
        )
        return evidence, self._key.sign(finalization_message(self.entry_id, evidence))

    def corrections(self, observed):
        batch = []
        for config, event in islice(self._corrections(observed), MAX_CORRECTIONS + 1):
            if len(batch) == MAX_CORRECTIONS:
                raise ValueError('oversized correction batch')
            config, event = deepcopy((config, event))
            config = Engine(config).config
            if (set(event) != {'kind', 'day', 'at', 'measured', 'actual', 'source', 'final'}
                    or event['kind'] != 'actual' or event['final'] is not True
                    or event['source'] != config['actual_source'] or not valid(event['actual'])
                    or not stamp(event['measured']) <= stamp(event['at']) <= stamp(observed)):
                raise ValueError('invalid provider correction')
            batch.append((event, self._key.sign(correction_message(self.entry_id, config, event))))
        return tuple(batch)
