"""Authenticated daily correction transaction; no Recorder-derived authority."""
from contextlib import closing
from dataclasses import dataclass
import hmac
from .hardened import canonical, sign
from .engine import stamp


@dataclass(frozen=True)
class AuthorityCorrectionBatch:
    corrections: tuple
    verification_key: bytes


@dataclass(frozen=True)
class ProviderCorrectionBatch:
    corrections: tuple
    verify: object


def sign_authority_correction(config, event, key):
    """Wire-format MAC for the independent correction publisher."""
    if not isinstance(key, bytes) or len(key) != 32:
        raise ValueError('independent correction key required')
    return hmac.digest(key, b'zeus-daily-correction-v1\0' + canonical(config, event), 'sha256').hex()


def reconcile_daily(pipeline, corrections, now):
    """Apply externally authenticated daily corrections under the durable guard.

    Exact retries are harmless. Invalid evidence leaves the existing fail-closed
    latch in place. This entry point cannot release an existing quarantine.
    """
    authority = corrections if isinstance(corrections, (AuthorityCorrectionBatch, ProviderCorrectionBatch)) else None
    corrections = list(authority.corrections if authority is not None else corrections)
    with pipeline.guard() as (p, c):
        with closing(p.connect(c)) as db, db:
            p.setup(db)
            return reconcile_daily_transaction(p, c, db, corrections, now, authority)


def reconcile_daily_transaction(p, c, db, corrections, now, authority=None):
    """Run recovery inside the caller's existing protected transaction."""
    p.replay_verified(db, c)
    prior = {}
    for raw, in db.execute('SELECT data FROM learning_evidence WHERE fingerprint=? ORDER BY seq', (c.key,)):
        event = p.open(c, raw)
        if event['kind'] == 'recovery':
            for corrected, signature in event['corrections']:
                prior[corrected['day']] = corrected
    pending = []
    seen = set()
    for event, signature in corrections:
        learning_key = p.key(c)
        local_signature = sign(c.config, event, learning_key)
        expected_signature = local_signature
        if isinstance(authority, AuthorityCorrectionBatch):
            if hmac.compare_digest(authority.verification_key, learning_key):
                raise ValueError('correction and learning keys must be independent')
            expected_signature = sign_authority_correction(c.config, event, authority.verification_key)
        if isinstance(authority, ProviderCorrectionBatch):
            verified = authority.verify(c.config, event, signature)
        else:
            verified = isinstance(signature, str) and hmac.compare_digest(expected_signature, signature)
        if verified is not True:
            raise ValueError('correction signature')
        day = event['day']
        if day in seen or stamp(event['at']) > stamp(now):
            raise ValueError('duplicate or future correction')
        seen.add(day)
        if prior.get(day) != event:
            pending.append((event, local_signature))
    if not pending:
        return 'unchanged'
    expected = p.stage_recovery(db, c, pending, now)
    if p.activate_recovery(db, c) != expected:
        raise ValueError('reconciliation mismatch')
    p.pin(c)
    return 'reconciled'
