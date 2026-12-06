"""Persistent reader for independently signed finalization attestations.
The verification key must be provisioned independently of Recorder and learning.
This module never generates attestations from statistics or elapsed time.
"""
import hashlib
import hmac
import json
import sqlite3
from contextlib import closing
from .ha_recorder import utc
from .measurement_provenance import Finalization, Mapping


def payload(f):
    return json.dumps(['zeus-finalization-v1', f.site, f.source, f.revision,
                       f.fingerprint, utc(f.through).isoformat(),
                       utc(f.issued).isoformat()], separators=(',', ':')).encode()


class VerifiedFinalizationReader:
    """Share identity, chronology and durable monotonicity across wire formats."""

    def __init__(self, path, fetch, verify):
        self.path, self.fetch, self.verify = path, fetch, verify
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS authority_watermark (identity TEXT PRIMARY KEY, through TEXT NOT NULL, issued TEXT NOT NULL)')

    def __call__(self, mapping, fingerprint):
        if not isinstance(mapping, Mapping):
            raise ValueError('mapping required')
        f, signature = self.fetch(mapping, fingerprint)
        identity = (mapping.site, mapping.source, mapping.revision, fingerprint)
        if not isinstance(f, Finalization) or (f.site, f.source, f.revision, f.fingerprint) != identity:
            raise ValueError('authority identity mismatch')
        if not self.verify(f, signature):
            raise ValueError('invalid authority signature')
        t, i = utc(f.through), utc(f.issued)
        from datetime import datetime, timezone
        if not t <= i <= datetime.now(timezone.utc):
            raise ValueError('invalid authority chronology')
        k = json.dumps(identity, separators=(',', ':'))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT through, issued FROM authority_watermark WHERE identity=?', (k,)).fetchone()
            if old and (t < utc(old[0]) or i < utc(old[1])):
                raise ValueError('regressing authority watermark')
            db.execute('INSERT OR REPLACE INTO authority_watermark VALUES (?,?,?)', (k, t.isoformat(), i.isoformat()))
        return f


class SignedFinalizationReader(VerifiedFinalizationReader):
    def __init__(self, path, verification_key, fetch):
        if not isinstance(verification_key, bytes) or len(verification_key) < 32:
            raise ValueError('independent authority key required')
        self.key = verification_key
        super().__init__(path, fetch, self.verify_mac)

    def verify_mac(self, evidence, signature):
        return isinstance(signature, str) and hmac.compare_digest(
            hmac.new(self.key, payload(evidence), hashlib.sha256).hexdigest(), signature
        )
