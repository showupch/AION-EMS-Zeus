"""Offline only. Phase 6 parameters retained; strict evidence gate."""
import datetime as dt, hashlib, json, math, statistics, os, tempfile
from pathlib import Path
from zoneinfo import ZoneInfo

def valid(x): return isinstance(x,(int,float)) and not isinstance(x,bool) and math.isfinite(x) and x>=0

def stamp(x):
    t=dt.datetime.fromisoformat(x)
    if t.tzinfo is None: raise ValueError('naive timestamp')
    return t

class Engine:
    def __init__(self, config):
        self.config=json.loads(json.dumps(config,allow_nan=False)); self.cap=config['capacity']
        if not valid(self.cap) or self.cap==0: raise ValueError('capacity')
        for k in ('site','geometry','sensors','model','timezone','actual_source'):
            if not config.get(k): raise ValueError(k)
        self.zone=ZoneInfo(config['timezone']); self.key=hashlib.sha256(json.dumps(self.config,sort_keys=True).encode()).hexdigest()
        self.rows={}; self.streak=0; self.last=None
    def cutoff(self,d): return dt.datetime.combine(d-dt.timedelta(days=1),dt.time(23),self.zone)
    def step(self, day, baseline, captured, actual=None, actual_at=None, source=None, historical=False):
        d=dt.date.fromisoformat(day)
        if self.last and day<=self.last: raise ValueError('duplicate or out of order')
        if self.last and d-dt.date.fromisoformat(self.last)!=dt.timedelta(days=1): self.streak=0
        self.last=day
        def forecast_ok():
            if not valid(baseline): return False
            try:
                t=stamp(captured); return self.cutoff(d)-dt.timedelta(hours=24)<=t<=self.cutoff(d)
            except (ValueError,TypeError): return historical and not captured
        def actual_ok():
            if not valid(actual) or source!=self.config['actual_source']: return False
            try: return stamp(actual_at).astimezone(self.zone).date()==d
            except (ValueError,TypeError): return historical and not actual_at
        ok=forecast_ok(); aok=actual_ok(); p=baseline if valid(baseline) else None; candidate=p; weight=0; reason='warmup'
        # Contiguous calendar evidence only; no bridging missing days.
        hist=[]
        for lag in range(2,16):
            h=self.rows.get((d-dt.timedelta(days=lag)).isoformat())
            if not h or not h['eligible'] or h['historical']!=historical: break
            hist.insert(0,h)
        if not ok: reason='invalid_forecast'
        elif len(hist)>=7:
            r=[h['actual']-h['baseline'] for h in hist]; delta=max(-self.cap*.37,min(self.cap*.37,statistics.median(r)))
            candidate=max(0,baseline+.5*delta)
            base=statistics.mean(abs(v) for v in r[-7:]); err=statistics.mean(abs(h['actual']-h['candidate']) for h in hist[-7:])
            if not delta or statistics.median(r[-7:])*delta<=0 or any(v*delta<=0 for v in r[-2:]): reason='recent_direction_veto'
            elif base<=0 or err>base*.95: reason='performance_veto'
            else:
                self.streak+=1; weight=min(1,self.streak/2); p=baseline+weight*(candidate-baseline); reason='active' if weight==1 else 'ramp'
        if not weight: self.streak=0
        self.rows[day]=dict(actual=actual if aok else None,baseline=baseline if ok else None,candidate=candidate if ok else None,eligible=ok and aok,historical=historical)
        return dict(prediction=p,weight=weight,reason=reason,eligible=ok and aok)
    def save(self,path):
        payload=dict(version=1,key=self.key,rows=self.rows,streak=self.streak,last=self.last)
        raw=json.dumps(payload,sort_keys=True,allow_nan=False); envelope=json.dumps(dict(payload=raw,checksum=hashlib.sha256(raw.encode()).hexdigest()))
        path=Path(path); fd,tmp=tempfile.mkstemp(dir=path.parent)
        try:
            with os.fdopen(fd,'w') as f: f.write(envelope); f.flush(); os.fsync(f.fileno())
            os.replace(tmp,path)
        finally:
            if os.path.exists(tmp): os.unlink(tmp)
    @classmethod
    def load(cls,config,path):
        e=cls(config)
        try:
            x=json.loads(Path(path).read_text()); raw=x['payload']; assert hashlib.sha256(raw.encode()).hexdigest()==x['checksum']; s=json.loads(raw)
            assert s['version']==1 and s['key']==e.key
            assert isinstance(s['streak'],int) and s['streak']>=0
            assert s['last']==max(s['rows'],default=None)
            for d,r in s['rows'].items():
                dt.date.fromisoformat(d)
                assert all(r[k] is None or valid(r[k]) for k in ('actual','baseline','candidate'))
                assert not r['eligible'] or all(valid(r[k]) for k in ('actual','baseline','candidate'))
            e.rows=s['rows']; e.streak=s['streak']; e.last=s['last']; return e,'restored'
        except (OSError,ValueError,KeyError,TypeError,AssertionError): return e,'reset'
