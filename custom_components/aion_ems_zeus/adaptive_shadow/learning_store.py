"""Detached per-entry persistent learning boundary; no automatic activation."""
from pathlib import Path
from copy import deepcopy
from .engine import Engine
from .controlled_recovery import ControlledRecovery
from .unified import digest

class LearningStore:
    def __init__(self, root, entry_id, provider, keys):
        if not isinstance(entry_id, str) or not entry_id.strip():
            raise ValueError('entry identity required')
        self.root = Path(root) / ('entry-' + digest(entry_id))
        self.provider = provider
        self.site = Engine(provider()).config['site']
        self.pipeline = ControlledRecovery(self.root, self.config, keys)

    def config(self):
        config = deepcopy(self.provider())
        if Engine(config).config['site'] != self.site:
            raise ValueError('installation identity changed')
        return config

    def resume_committed_recovery(self):
        """Only resume a pre-existing authenticated commit; never create corrections."""
        c = Engine(self.config())
        latch = self.pipeline.root / ('protected-' + digest(c.config['site']) + '.pending')
        if not latch.exists():
            return False
        self.pipeline.recover_quarantine(fingerprint=c.key)
        return True

    def inspect(self):
        """Read authenticated state under existing quarantine guard."""
        try:
            with self.pipeline.guard() as (p, c):
                from contextlib import closing
                with closing(p.connect(c)) as db, db:
                    p.setup(db)
                    state = p.load(db, c)
                    p.pin(c)
                    result = {'status': 'restored' if state.engine.last else 'warmup',
                              'days': len(state.engine.rows), 'last': state.engine.last}
            return result
        except Exception:
            return {'status': 'baseline_retained', 'days': 0, 'last': None}
