"""Read externally issued attestations from a bounded local inbox.
The external authority owns publication (atomic replacement) and its key.
No Recorder data is used to create or certify evidence here.
"""
import json
from pathlib import Path
from .measurement_provenance import Finalization


def decode_document(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('duplicate authority field')
            result[key] = value
        return result

    return json.loads(raw, object_pairs_hook=unique)


class AuthorityInbox:
    def __init__(self, path):
        self.path = Path(path)

    def read_document(self):
        with self.path.open('rb') as stream:
            raw = stream.read(16385)
        if len(raw) > 16384:
            raise ValueError('oversized authority evidence')
        return decode_document(raw)

    def __call__(self, mapping, fingerprint):
        doc = self.read_document()
        if not isinstance(doc, dict) or set(doc) != {'evidence', 'signature'}:
            raise ValueError('invalid authority envelope')
        fields = doc['evidence']
        if not isinstance(fields, dict) or set(fields) != {'site','source','revision','fingerprint','through','issued'} or not all(isinstance(v,str) and v for v in fields.values()):
            raise ValueError('invalid authority evidence')
        f = Finalization(**fields)
        if (f.site,f.source,f.revision,f.fingerprint) != (mapping.site,mapping.source,mapping.revision,fingerprint):
            raise ValueError('authority identity mismatch')
        return f, doc['signature']
