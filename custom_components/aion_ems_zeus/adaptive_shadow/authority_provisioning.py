"""Provision per-entry consumers from credentials installed by an independent authority."""

import hmac
import os
import stat
from contextlib import contextmanager
from pathlib import Path

from .authority_inbox import AuthorityInbox, decode_document
from .historical_reconciliation import AuthorityCorrectionBatch
from .key_store import entry_root
from .native_authority import AuthorityBinding
from .signed_finalization import SignedFinalizationReader


@contextmanager
def private_directory(path, *, relative_to=None, optional=False):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=relative_to)
    except FileNotFoundError:
        if not optional:
            raise
        yield None
        return
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('unsafe authority directory')
        yield fd
    finally:
        os.close(fd)


def read_private(directory, name, limit):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('unsafe authority file')
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('oversized authority file')
    return raw


class NativeInbox(AuthorityInbox):
    def read_document(self, *, missing=None):
        with private_directory(self.path.parent.parent) as root:
            with private_directory(self.path.parent.name, relative_to=root) as directory:
                try:
                    raw = read_private(directory, self.path.name, 16384)
                except FileNotFoundError:
                    if missing is not None:
                        return missing
                    raise
                return decode_document(raw)


class CorrectionInbox(NativeInbox):
    def __init__(self, path, key):
        super().__init__(path)
        self._key = key

    def __call__(self, observed):
        document = self.read_document(missing=[])
        if not isinstance(document, list):
            raise ValueError('invalid correction batch')
        corrections = []
        for envelope in document:
            if not isinstance(envelope, dict) or set(envelope) != {'event', 'signature'}:
                raise ValueError('invalid correction envelope')
            corrections.append((envelope['event'], envelope['signature']))
        return AuthorityCorrectionBatch(tuple(corrections), self._key) if corrections else ()


def provision(root, entry_id):
    """Load the complete trust configuration or refuse activation."""
    root = Path(root)
    path = entry_root(root, entry_id)
    # A missing entry directory means the independent authority was never configured.
    with private_directory(root, optional=True) as directory:
        if directory is None:
            return None
        with private_directory(path.name, relative_to=directory, optional=True) as entry_directory:
            if entry_directory is None:
                return None
            finalization_key = read_private(entry_directory, 'finalization.key', 32)
            correction_key = read_private(entry_directory, 'correction.key', 32)
            if (len(finalization_key) != 32 or len(correction_key) != 32
                    or hmac.compare_digest(finalization_key, correction_key)):
                raise ValueError('distinct independent authority keys required')
            watermark = open_watermark(path, entry_directory)
            finalization = SignedFinalizationReader(watermark, finalization_key,
                                                    NativeInbox(path / 'finalization.json'))
            correction = CorrectionInbox(path / 'corrections.json', correction_key)
            return AuthorityBinding(entry_id, finalization, correction)

def open_watermark(path, entry_directory):
    """Initialize a private regular SQLite file shared by both verifier formats."""
    watermark = path / 'watermark.sqlite'
    fd = os.open(watermark.name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
                 0o600, dir_fd=entry_directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('unsafe authority watermark')
    finally:
        os.close(fd)
    return watermark
