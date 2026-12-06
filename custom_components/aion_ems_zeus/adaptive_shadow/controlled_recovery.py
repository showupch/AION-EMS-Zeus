"""Offline explicit destructive reset of quarantined experimental state only."""
import os, fcntl, tempfile, secrets
from pathlib import Path
from .engine import Engine, stamp, valid
from .unified import digest
from .recovery_bridge import RecoveryBridge
from .hardened import sign
import hmac

class ControlledRecovery(RecoveryBridge):
    def recover_quarantine(self, *, fingerprint, corrections=None, now=None):
        """Offline non-destructive recovery. Commit before releasing the latch.

        Resume only from an authenticated receipt bound to this latch episode.
        """
        from contextlib import closing
        c = Engine(self.provider())
        if fingerprint != c.key:
            raise ValueError('configuration mismatch')
        stem = 'protected-' + digest(c.config['site'])
        latch = self.root / (stem + '.pending')
        def pinned():
            if Engine(self.provider()).key != c.key:
                raise ValueError('configuration changed')
            return c.config
        with open(self.root / (stem + '.lock'), 'a+b') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not latch.is_file():
                raise ValueError('not quarantined')
            pinned()
            # Bind the receipt to this quarantine episode, never a later latch.
            corrections = list(corrections) if corrections is not None else None
            marker = latch.read_bytes()
            if marker == b'pending or quarantined\n':
                if corrections is None: raise ValueError('no committed recovery receipt')
                marker = b'recovery:' + secrets.token_hex(32).encode() + b'\n'
                fd, name = tempfile.mkstemp(dir=self.root, prefix=stem+'.')
                try:
                    with os.fdopen(fd, 'wb') as f:
                        f.write(marker); f.flush(); os.fsync(f.fileno())
                    os.replace(name, latch)
                finally:
                    if os.path.exists(name): os.unlink(name)
                self.sync()
            if not marker.startswith(b'recovery:') or len(marker)!=74:
                raise ValueError('invalid quarantine marker')
            p = self.inner_class(self.root, pinned, self.keys)
            with closing(p.connect(c)) as db, db:
                p.setup(db)
                db.execute('CREATE TABLE IF NOT EXISTS quarantine_receipt (fingerprint TEXT PRIMARY KEY, data TEXT NOT NULL)')
                row = db.execute('SELECT data FROM quarantine_receipt WHERE fingerprint=?',(c.key,)).fetchone()
                receipt = p.open(c,row[0]) if row else None
                request = digest([list(corrections),stamp(now).isoformat()]) if corrections is not None else None
                if receipt and receipt['marker']==marker.decode():
                    if request is not None and request!=receipt['request']:
                        raise ValueError('recovery request mismatch')
                    result = p.state_payload(p.replay_verified(db,c))
                    if receipt['head']!=p.verify_evidence(db,c) or receipt['state']!=digest(result):
                        raise ValueError('recovery receipt mismatch')
                else:
                    if corrections is None: raise ValueError('no committed recovery receipt')
                    result = p.stage_recovery(db, c, corrections, now)
                    if p.activate_recovery(db, c) != result:
                        raise ValueError('recovery mismatch')
                    receipt = dict(marker=marker.decode(),request=request,head=p.verify_evidence(db,c),state=digest(result))
                    db.execute('INSERT OR REPLACE INTO quarantine_receipt VALUES (?,?)',(c.key,p.seal(c,receipt)))
                pinned()
            self.sync()
            pinned()
            latch.unlink()
            try:
                self.sync()
            except BaseException:
                # Restore fail-closed intent if directory durability fails.
                with open(latch, 'xb') as f:
                    f.write(marker)
                    f.flush(); os.fsync(f.fileno())
                self.sync()
                raise
            return result

    def reset_quarantine(self, *, fingerprint, confirm=False):
        if confirm is not True: raise ValueError('explicit reset approval required')
        c=Engine(self.provider())
        if fingerprint!=c.key: raise ValueError('configuration mismatch')
        stem='protected-'+digest(c.config['site'])
        latch=self.root/(stem+'.pending')
        with open(self.root/(stem+'.lock'),'a+b') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            if not latch.is_file(): raise ValueError('not quarantined')
            archive=Path(tempfile.mkdtemp(prefix='quarantine-',dir=self.root))
            db='atomic-'+digest(c.config['site'])+'.db'
            for suffix in ('','-journal','-wal','-shm'):
                src=self.root/(db+suffix)
                if src.exists(): os.replace(src,archive/src.name)
            fd=os.open(archive,os.O_RDONLY)
            try: os.fsync(fd)
            finally: os.close(fd)
            self.sync()
            if Engine(self.provider()).key!=c.key: raise ValueError('configuration changed')
            latch.unlink(); self.sync()
            return archive

    def ingest(self,event,signature):
        # Authenticated but explicitly unfinished daily evidence can wait.
        if isinstance(event,dict) and event.get('final') is False:
            try:
                with self.guard() as (p,c):
                    if set(event)!={'kind','day','at','measured','actual','source','final'} or event['kind']!='actual' or event['source']!=c.config['actual_source'] or not valid(event['actual']) or stamp(event['measured'])>stamp(event['at']) or not hmac.compare_digest(sign(c.config,event,p.key(c)),signature):
                        raise ValueError('invalid evidence')
                    from datetime import date
                    if date.fromisoformat(event['day']).isoformat()!=event['day']: raise ValueError('day')
                return 'deferred'
            except Exception: return 'rejected'
        return super().ingest(event,signature)
