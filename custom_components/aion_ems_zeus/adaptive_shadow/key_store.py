"""Local POSIX key provisioning; never replace missing keys for existing state."""
import os
import stat
import secrets
import fcntl
from pathlib import Path
from .unified import digest


def provision(root):
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.is_symlink():
        raise ValueError('symlink storage')
    flags = os.O_NOFOLLOW | os.O_CLOEXEC
    with os.fdopen(os.open(root / '.key.lock', os.O_CREAT | os.O_RDWR | flags, 0o600), 'r+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = root / 'learning.key'
        try:
            fd = os.open(path, os.O_RDONLY | flags | os.O_NONBLOCK)
        except FileNotFoundError:
            if any(p.name != '.key.lock' for p in root.iterdir()):
                raise ValueError('missing key for existing storage')
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | flags, 0o600)
            with os.fdopen(fd, 'wb') as f:
                f.write(secrets.token_bytes(32)); f.flush(); os.fsync(f.fileno())
            d = os.open(root, os.O_DIRECTORY | flags)
            try: os.fsync(d)
            finally: os.close(d)
            fd = os.open(path, os.O_RDONLY | flags | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as f:
            s = os.fstat(f.fileno())
            if not stat.S_ISREG(s.st_mode) or s.st_uid != os.getuid() or s.st_mode & 0o077:
                raise ValueError('unsafe key file')
            key = f.read(33)
            if len(key) != 32:
                raise ValueError('invalid key length')
        return key


def entry_root(root, entry_id):
    if not isinstance(entry_id, str) or not entry_id.strip():
        raise ValueError('entry identity required')
    return Path(root) / ('entry-' + digest(entry_id))
