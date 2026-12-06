"""Offline orchestration. Dedicated state directory; no production publishing."""
from copy import deepcopy
from datetime import timedelta, timezone
import hashlib, json, sqlite3, fcntl
from pathlib import Path
from contextlib import closing
from .engine import Engine, stamp, valid
from .hourly_shadow import GuardedAdapter, project
from .energy_shadow import simulate
from .confidence import diagnostics
from .reference.forecast_v2_guard import inspect_v2_reference


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,allow_nan=False).encode()).hexdigest()

class Pipeline:
    def __init__(self, root, provider, keys):
        self.root=Path(root); self.provider=provider; self.keys=keys

    def run(self, summary, rows, captured, at, battery, solar_limit_w):
        out=dict(shadow_only=True,status='unavailable',baseline=None,shadow=None,calendar=None,rolling_trust=None,rolling_planning_range=None)
        try:
            summary,rows,battery=deepcopy((summary,rows,battery))
            cfg=Engine(self.provider()); now=stamp(at); target=(now.astimezone(cfg.zone).date()+timedelta(days=1)).isoformat()
            base=simulate(rows,at,battery,solar_limit_w)
            out.update(baseline=base,shadow=deepcopy(base),status='baseline_fallback')
            ref,diag=inspect_v2_reference(summary,target,now)
            if ref is None: return dict(out,reason=diag['reason'])
            if stamp(captured)!=stamp(ref['forecast_v2_generated_at']): raise ValueError('capture mismatch')
            matches=[r for r in summary['daily_forecast'] if r['date']==target]
            if len(matches)!=1 or not valid(matches[0]['expected_solar_kwh']) or abs(matches[0]['expected_solar_kwh']-ref['forecast_v2_kwh'])>.005: raise ValueError('daily mismatch')
            floor=now.astimezone(timezone.utc).replace(minute=0,second=0,microsecond=0).isoformat()
            baseline=ref['forecast_v2_kwh']
            project(rows,target,baseline,baseline,cfg.zone,floor)
            identity=digest([cfg.key,summary,rows,captured,at,battery,solar_limit_w])
            site=digest(cfg.config['site']); root=self.root/site; root.mkdir(parents=True,exist_ok=True)
            def pinned():
                current=Engine(self.provider())
                if current.key!=cfg.key: raise ValueError('configuration changed')
                return current.config
            with open(root/'pipeline.lock','a+b') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                with closing(sqlite3.connect(root/'capture.db',timeout=1)) as db:
                    db.execute('CREATE TABLE IF NOT EXISTS capture (id INTEGER PRIMARY KEY CHECK(id=1), day TEXT, identity TEXT)')
                    old=db.execute('SELECT day,identity FROM capture WHERE id=1').fetchone()
                    if old and target<=old[0]: return dict(out,reason='duplicate_or_old_capture')
                    pinned()
                    # Reserve before mutating learning. A crash may lose a day, never replay it.
                    db.execute('INSERT OR REPLACE INTO capture VALUES (1,?,?)',(target,identity)); db.commit()
                    result=GuardedAdapter(root,pinned,self.keys).capture(summary,captured,at)
                    if result['status'] not in ('new','restored','reset'): return dict(out,reason=result['status'])
                    candidate=result['candidate_kwh']
                    p=project(rows,target,baseline,candidate,cfg.zone,floor)
                    shadow=simulate(p['hourly'],at,battery,solar_limit_w)
                    pinned()
                    # No trusted historical archive connected: do not manufacture confidence.
                    cal=diagnostics(cfg.config,summary,target,at,[],candidate,cfg.config['model'])
                    out.update(status='projected',shadow=shadow,calendar=cal,capture_id=identity,configuration=cfg.key,calendar_candidate_kwh=candidate,reason=result['reason'])
            return out
        except Exception as exc:
            return dict(out,reason=type(exc).__name__)

    def ingest(self,event,signature):
        try:
            cfg=Engine(self.provider()); root=self.root/digest(cfg.config['site'])
            def pinned():
                current=Engine(self.provider())
                if current.key!=cfg.key: raise ValueError('configuration changed')
                return current.config
            with open(root/'pipeline.lock','a+b') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                return GuardedAdapter(root,pinned,self.keys).ingest(event,signature)
        except Exception: return 'rejected'
