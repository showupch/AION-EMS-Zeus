"""Offline strict lifecycle. Caller timestamps and source identity are assertions."""
from .engine import Engine, valid, stamp
import datetime as dt, json, hashlib, os, tempfile
from pathlib import Path

def require(ok):
    if not ok: raise ValueError('invalid lifecycle or state')

class Lifecycle:
    def __init__(self, config):
        self.engine=Engine(config); self.events=[]; self.clock=None
    def apply(self, event):
        e=self.engine; kind=event['kind']; day=event['day']; d=dt.date.fromisoformat(day)
        require(day==d.isoformat()); now=stamp(event['at']); require(self.clock is None or now>=self.clock)
        if kind=='forecast':
            require(set(event)=={'kind','day','at','captured','baseline'})
            captured=stamp(event['captured']); require(captured<=now<=e.cutoff(d)); require(valid(event['baseline']))
            require(captured>=e.cutoff(d)-dt.timedelta(hours=24))
            # A measurement not yet available at this decision cannot enter history.
            result=e.step(day,event['baseline'],event['captured'])
        elif kind=='actual':
            require(set(event)=={'kind','day','at','measured','actual','source','final'})
            require(day in e.rows and not e.rows[day]['eligible']); require(event['final'] is True)
            require(valid(event['actual']) and event['source']==e.config['actual_source'])
            measured=stamp(event['measured']); end=dt.datetime.combine(d+dt.timedelta(days=1),dt.time(),e.zone)
            require(end<=measured<=now)
            require(e.rows[day]['baseline'] is not None)
            e.rows[day].update(actual=event['actual'],eligible=True); result=None
        else: raise ValueError('unknown event')
        self.clock=now; self.events.append(dict(event)); return result
    def save(self,path):
        path=Path(path); raw=json.dumps(dict(version=2,key=self.engine.key,events=self.events),sort_keys=True,allow_nan=False)
        envelope=json.dumps(dict(payload=raw,checksum=hashlib.sha256(raw.encode()).hexdigest()))
        fd,tmp=tempfile.mkstemp(dir=path.parent)
        try:
            with os.fdopen(fd,'w') as f: f.write(envelope); f.flush(); os.fsync(f.fileno())
            os.replace(tmp,path)
            fd=os.open(path.parent,os.O_RDONLY)
            try: os.fsync(fd)
            finally: os.close(fd)
        finally:
            if os.path.exists(tmp): os.unlink(tmp)
    @classmethod
    def load(cls,config,path):
        obj=cls(config)
        try:
            x=json.loads(Path(path).read_text()); require(set(x)=={'payload','checksum'}); raw=x['payload']; require(hashlib.sha256(raw.encode()).hexdigest()==x['checksum']); s=json.loads(raw)
            require(set(s)=={'version','key','events'} and type(s['version']) is int and s['version']==2 and s['key']==obj.engine.key and type(s['events']) is list)
            for event in s['events']: obj.apply(event)
            return obj,'restored'
        except (OSError,ValueError,TypeError,KeyError,AttributeError,OverflowError): return cls(config),'reset'
