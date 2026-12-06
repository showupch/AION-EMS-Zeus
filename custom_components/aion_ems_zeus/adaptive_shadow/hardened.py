"""Offline authenticated ingress and durable fail-closed latch (POSIX)."""
import hashlib,hmac,json,os,fcntl
from pathlib import Path
from .engine import Engine,valid
from .operational import Store
from contextlib import contextmanager

def canonical(config,event):
    return json.dumps([Engine(config).key,event],sort_keys=True,separators=(',',':'),allow_nan=False).encode()

def sign(config,event,key):
    return hmac.new(key,canonical(config,event),hashlib.sha256).hexdigest()

class Hardened:
    def __init__(self,root,provider,key_provider):
        self.root=Path(root); self.provider=provider; self.keys=key_provider; self.blocked=set()
    def apply(self,event,signature=None):
        baseline=event.get('baseline'); forecast=event.get('kind')=='forecast'
        if forecast and not valid(baseline): return None,'invalid_baseline'
        fallback=(dict(prediction=baseline,weight=0,reason='safety_fallback',eligible=False) if forecast else None,'rejected')
        sitekey=None
        try:
            config=Engine(self.provider()).config
            site=config['site']
            if not isinstance(site,str) or not site.strip(): raise ValueError('site')
            sitekey=hashlib.sha256(site.encode()).hexdigest()
            if sitekey in self.blocked: return fallback
            with open(self.root/(sitekey+'.lock'),'a+b') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX)
                latch=self.root/(sitekey+'.pending')
                # Exclusive durable intent: crash or exception leaves quarantine behind.
                fd=os.open(latch,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
                with os.fdopen(fd,'wb') as stream:
                    stream.write(b'pending or quarantined\n'); stream.flush(); os.fsync(stream.fileno())
                self.sync()
                def pinned():
                    current=Engine(self.provider()).config
                    if current!=config: raise ValueError('configuration changed')
                    return current
                def verify(c,e):
                    key=self.keys(c['site'],c['actual_source'])
                    return isinstance(key,bytes) and len(key)>=32 and isinstance(signature,str) and hmac.compare_digest(sign(c,e,key),signature)
                result=Store(self.root/(sitekey+'.db'),pinned,verify).apply(event)
                latch.unlink(); self.sync()
                return result
        except Exception:
            if sitekey is not None: self.blocked.add(sitekey)
            return fallback
    def sync(self):
        fd=os.open(self.root,os.O_RDONLY)
        try: os.fsync(fd)
        finally: os.close(fd)
