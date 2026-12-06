"""Offline fail-closed boundary. Trusted adapter and external configuration coordination required."""
from .engine import Engine, valid
from .operational import Store
import hashlib, json
from pathlib import Path

class SafeStore:
    def __init__(self, root, config_provider, verify_actual):
        self.root=Path(root); self.provider=config_provider; self.verifier=verify_actual
        self.blocked=set()
    def apply(self,event):
        kind=event.get('kind'); baseline=event.get('baseline')
        if kind=='forecast' and not valid(baseline):
            return None,'invalid_baseline'
        key=None
        try:
            config=Engine(self.provider()).config
            site=config['site']
            if not isinstance(site,str) or not site.strip(): raise ValueError('site')
            key=hashlib.sha256(site.encode()).hexdigest()
            if key in self.blocked: raise ValueError('quarantined')
            def pinned():
                current=Engine(self.provider()).config
                if current!=config: raise ValueError('configuration changed')
                return current
            result,status=Store(self.root/(key+'.db'),pinned,self.verifier).apply(event)
            return result,status
        except Exception:
            # Do not expose a candidate after an uncertain transaction. No automatic repair.
            if key is not None: self.blocked.add(key)
            return (dict(prediction=baseline,weight=0,reason='safety_fallback',eligible=False) if kind=='forecast' else None),'rejected'
