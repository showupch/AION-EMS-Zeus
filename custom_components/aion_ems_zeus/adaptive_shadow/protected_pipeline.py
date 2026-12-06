"""Offline safety boundary for atomic pipeline. No production publication."""
import os, fcntl
from contextlib import contextmanager
from datetime import timedelta, timezone
from .engine import Engine, stamp
from .atomic_pipeline import AtomicPipeline
from .unified import digest
from .energy_shadow import simulate

class ProtectedPipeline(AtomicPipeline):
 inner_class = AtomicPipeline
 def sync(self):
  fd=os.open(self.root,os.O_RDONLY)
  try: os.fsync(fd)
  finally: os.close(fd)
 @contextmanager
 def guard(self):
  c=Engine(self.provider()); self.root.mkdir(parents=True,exist_ok=True)
  stem='protected-'+digest(c.config['site']); latch=self.root/(stem+'.pending')
  with open(self.root/(stem+'.lock'),'a+b') as lock:
   fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
   fd=os.open(latch,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
   with os.fdopen(fd,'wb') as f:
    f.write(b'pending or quarantined\n'); f.flush(); os.fsync(f.fileno())
   self.sync()
   # Pin configuration for every nested operation, including database selection.
   def pinned():
    if Engine(self.provider()).key!=c.key: raise ValueError('configuration changed')
    return c.config
   yield self.inner_class(self.root,pinned,self.keys),c
   pinned(); latch.unlink(); self.sync()
 def accepted_windows(self, now):
  """Authenticated retained rolling windows, scoped to current configuration."""
  from contextlib import closing
  with self.guard() as (p,c):
   with closing(p.connect(c)) as db,db:
    p.setup(db)
    cutoff=stamp(now)-timedelta(days=90)
    windows=[]
    for start,raw in db.execute('SELECT start,data FROM actuals WHERE fingerprint=? ORDER BY start',(c.key,)):
     event=p.open(c,raw)
     a,b=stamp(event['start']),stamp(event['end'])
     if (event['start']!=start or event['kind']!='rolling_actual' or
         event['source']!=c.config['actual_source'] or event['final'] is not True or
         b-a!=timedelta(days=1)):
      raise ValueError('invalid historical evidence')
     if a>=cutoff and b<=stamp(now): windows.append((a,b))
    p.pin(c)
    return c.key,tuple(windows)
 def run(self,summary,rows,captured,at,battery,solar_limit_w):
  out=dict(shadow_only=True,status='unavailable',baseline=None,shadow=None,rolling_trust=None,rolling_planning_range=None)
  try:
   base=self.simulate(rows,at,battery,solar_limit_w); out.update(status='baseline_fallback',baseline=base,shadow=base)
   with self.guard() as (p,c):
    def finalize(p,c,db,r):
     s=p.stats_in_transaction(c,db,at,r['shadow']['solar_kwh'])
     r.update(rolling_trust=s['trust_percent'],rolling_planning_range=s['planning_range'],matured_matches=s['matured_matches'],rolling_baseline_mae=s['baseline_mae'],rolling_adaptive_mae=s['adaptive_mae'])
     cutoff=(stamp(at).astimezone(timezone.utc)-timedelta(days=90)).isoformat()
     for table in ('captures','actuals'): db.execute(f'DELETE FROM {table} WHERE fingerprint!=?',(c.key,))
     for day,raw in db.execute('SELECT day,data FROM captures WHERE fingerprint=?',(c.key,)).fetchall():
      if stamp(p.open(c,raw)['start'])<stamp(cutoff): db.execute('DELETE FROM captures WHERE fingerprint=? AND day=?',(c.key,day))
     db.execute('DELETE FROM actuals WHERE fingerprint=? AND start<?',(c.key,cutoff))
     from .dashboard_daily import daily_quality_in_transaction
     r['daily_accuracy']=daily_quality_in_transaction(p,c,db,at)
     p.pin(c)
     return r
    r=p.run(summary,rows,captured,at,battery,solar_limit_w,finalize=finalize)
    if r['status']!='projected': raise ValueError('candidate rejected')
   return r
  except Exception: return dict(out,reason='protected_fallback')
 def ingest(self,event,signature):
  try:
   with self.guard() as (p,c):
    result=p.ingest(event,signature)
    if result not in ('accepted','duplicate'): raise ValueError('rejected')
   return result
  except Exception: return 'rejected'
 def mature(self,event,signature,now):
  with self.guard() as (p,c): p.mature(event,signature,now)
 def stats(self,now,prediction):
  with self.guard() as (p,c): return p.stats(now,prediction)
