"""Offline atomic candidate: one SQLite transaction for state, result and evidence.
Separate state namespace; no migration or production publishing.
"""
import json, sqlite3, hmac
from contextlib import closing
from datetime import timedelta, timezone
from pathlib import Path
from copy import deepcopy
from .engine import Engine, stamp, valid
from .lifecycle import Lifecycle
from .hardened import sign
from .unified import digest
from .hourly_shadow import project
from .energy_shadow import simulate
from .reference.forecast_v2_guard import inspect_v2_reference
from math import fsum, ceil

class AtomicPipeline:
 simulate = staticmethod(simulate)
 def __init__(self,root,provider,keys):
  self.root=Path(root); self.provider=provider; self.keys=keys
 def connect(self,c):
  self.root.mkdir(parents=True,exist_ok=True)
  db=sqlite3.connect(self.root/('atomic-'+digest(c.config['site'])+'.db'),timeout=2)
  try:
   db.execute('PRAGMA synchronous=FULL')
  except BaseException:
   db.close()
   raise
  return db
 def key(self,c):
  k=self.keys(c.config['site'],c.config['actual_source'])
  if not isinstance(k,bytes) or len(k)<32: raise ValueError('key')
  return k
 def seal(self,c,x): return json.dumps([x,sign(c.config,x,self.key(c))],allow_nan=False,sort_keys=True)
 def open(self,c,raw):
  x,s=json.loads(raw)
  if not hmac.compare_digest(s,sign(c.config,x,self.key(c))): raise ValueError('integrity')
  return x
 def setup(self,db):
  db.execute('BEGIN IMMEDIATE')
  db.execute('CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, fingerprint TEXT, data TEXT)')
  db.execute('CREATE TABLE IF NOT EXISTS captures (fingerprint TEXT, day TEXT, identity TEXT, data TEXT, PRIMARY KEY(fingerprint,day))')
  db.execute('CREATE TABLE IF NOT EXISTS actuals (fingerprint TEXT, start TEXT, data TEXT, PRIMARY KEY(fingerprint,start))')
  db.execute("CREATE TABLE IF NOT EXISTS learning_evidence (seq INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL, data TEXT NOT NULL)")
  db.execute("CREATE TABLE IF NOT EXISTS evidence_head (fingerprint TEXT PRIMARY KEY, data TEXT NOT NULL)")
 def evidence_commitment(self,db,c):
  count=0; chain=digest([])
  for seq,raw in db.execute('SELECT seq,data FROM learning_evidence WHERE fingerprint=? ORDER BY seq',(c.key,)):
   self.open(c,raw)
   count+=1; chain=digest([chain,seq,raw])
  return dict(count=count,chain=chain)
 def verify_evidence(self,db,c):
  row=db.execute('SELECT data FROM evidence_head WHERE fingerprint=?',(c.key,)).fetchone()
  actual=self.evidence_commitment(db,c)
  if not row or self.open(c,row[0])!=actual: raise ValueError('unverified evidence sequence')
  return actual
 def record_evidence(self,db,c,event):
  row=db.execute('SELECT data FROM evidence_head WHERE fingerprint=?',(c.key,)).fetchone()
  # Never bless an existing uncommitted journal or legacy learning state.
  if row: self.verify_evidence(db,c)
  else:
   if db.execute('SELECT 1 FROM learning_evidence WHERE fingerprint=?',(c.key,)).fetchone() or db.execute('SELECT 1 FROM state WHERE fingerprint=?',(c.key,)).fetchone():
    # Preserve legacy operation, but leave replay ineligible.
    db.execute('INSERT INTO learning_evidence(fingerprint,data) VALUES (?,?)',(c.key,self.seal(c,event)))
    return
  db.execute('INSERT INTO learning_evidence(fingerprint,data) VALUES (?,?)',(c.key,self.seal(c,event)))
  db.execute('INSERT OR REPLACE INTO evidence_head VALUES (?,?)',(c.key,self.seal(c,self.evidence_commitment(db,c))))
 def load(self,db,c):
  o=Lifecycle(c.config); r=db.execute('SELECT fingerprint,data FROM state WHERE id=1').fetchone()
  if r and r[0]==c.key:
   x=self.open(c,r[1]); o.engine.rows=x['rows']; o.engine.last=x['last']; o.engine.streak=x['streak']; o.clock=stamp(x['clock'])
  return o
 def replay_verified(self,db,c):
  """Read-only replay; reject incomplete legacy history or divergent state."""
  row=db.execute("SELECT fingerprint,data FROM state WHERE id=1").fetchone()
  if not row or row[0]!=c.key: raise ValueError("missing active state")
  self.verify_evidence(db,c)
  expected=self.open(c,row[1]); o=Lifecycle(c.config)
  events=self.recovery_events(db,c)
  for event in events: o.apply(event)
  if o.engine.last is None or self.state_payload(o)!=expected: raise ValueError("incomplete or divergent replay")
  self.pin(c)
  return o
 def recovery_events(self,db,c):
  events=[]; actuals={}
  for raw, in db.execute('SELECT data FROM learning_evidence WHERE fingerprint=? ORDER BY seq',(c.key,)):
   event=self.open(c,raw)
   if event['kind']=='recovery':
    for corrected,signature in event['corrections']:
     if not hmac.compare_digest(sign(c.config,corrected,self.key(c)),signature): raise ValueError('correction signature')
     index=actuals[corrected['day']]
     events[index]=dict(events[index],actual=corrected['actual'])
   else:
    if event['kind']=='actual': actuals[event['day']]=len(events)
    events.append(event)
  return events
 def activate_recovery(self,db,c):
  """Offline transactional primitive. Caller owns transaction and quarantine."""
  if not db.in_transaction: raise ValueError('transaction required')
  db.execute('SAVEPOINT activate_recovery')
  try:
   rebuilt=self.verify_recovery_proposal(db,c)
   proposal=self.open(c,db.execute('SELECT data FROM recovery_proposal WHERE fingerprint=?',(c.key,)).fetchone()[0])
   self.record_evidence(db,c,dict(kind='recovery',corrections=proposal['corrections'],at=proposal['at']))
   self.save(db,c,rebuilt)
   db.execute('CREATE TABLE IF NOT EXISTS recovery_boundary (fingerprint TEXT PRIMARY KEY, data TEXT NOT NULL)')
   db.execute('INSERT OR REPLACE INTO recovery_boundary VALUES (?,?)',(c.key,self.seal(c,dict(at=proposal['at']))))
   self.replay_verified(db,c)
   db.execute('DELETE FROM recovery_proposal WHERE fingerprint=?',(c.key,))
   self.pin(c)
   db.execute('RELEASE activate_recovery')
  except BaseException:
   db.execute('ROLLBACK TO activate_recovery'); db.execute('RELEASE activate_recovery'); raise
  return self.state_payload(rebuilt)
 def recovery_boundary(self,db,c):
  # Derive the cutoff from the authenticated journal, not a deletable cache.
  latest=None
  for raw, in db.execute('SELECT data FROM learning_evidence WHERE fingerprint=? ORDER BY seq',(c.key,)):
   event=self.open(c,raw)
   if event['kind']=='recovery':
    at=stamp(event['at'])
    if latest is not None and at<latest: raise ValueError('recovery chronology')
    latest=at
  if latest is not None or db.execute("SELECT 1 FROM evidence_head WHERE fingerprint=?",(c.key,)).fetchone(): self.verify_evidence(db,c)
  if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='recovery_boundary'").fetchone():
   row=db.execute('SELECT data FROM recovery_boundary WHERE fingerprint=?',(c.key,)).fetchone()
   if row and stamp(self.open(c,row[0])['at'])!=latest: raise ValueError('recovery boundary mismatch')
  return latest
 def replay_corrected(self,db,c,corrections,now):
  """Offline preview only: authenticate corrections and rebuild without writes.

  Original decision timestamps are retained for counterfactual replay, not
  represented as the time at which the corrected evidence became available.
  """
  self.replay_verified(db,c)
  now=stamp(now); replacements={}
  boundary=self.recovery_boundary(db,c)
  if boundary is not None and now<boundary: raise ValueError('stale recovery time')
  prior={}
  for raw, in db.execute('SELECT data FROM learning_evidence WHERE fingerprint=? ORDER BY seq',(c.key,)):
   event=self.open(c,raw)
   if event['kind']=='recovery':
    for corrected,_ in event['corrections']: prior[corrected['day']]=corrected
  for event,signature in deepcopy(corrections):
   if not hmac.compare_digest(sign(c.config,event,self.key(c)),signature): raise ValueError('correction signature')
   if set(event)!={'kind','day','at','measured','actual','source','final'} or event['kind']!='actual' or event['final'] is not True or event['source']!=c.config['actual_source'] or not valid(event['actual']): raise ValueError('correction evidence')
   if event['day'] in replacements or not stamp(event['measured'])<=stamp(event['at'])<=now: raise ValueError('correction timing or duplicate')
   previous=prior.get(event['day'])
   if previous and (stamp(event['at'])<=stamp(previous['at']) or stamp(event['measured'])<stamp(previous['measured'])): raise ValueError('stale repeated correction')
   replacements[event['day']]=event
  if not replacements: raise ValueError('no corrections')
  o=Lifecycle(c.config)
  for event in self.recovery_events(db,c):
   if event['kind']=='actual' and event['day'] in replacements:
    corrected=replacements.pop(event['day'])
    if stamp(corrected['measured'])<stamp(event['measured']) or stamp(corrected['at'])<stamp(event['at']): raise ValueError('stale correction')
    event=dict(event,actual=corrected['actual'])
   o.apply(event)
  if replacements: raise ValueError('correction without original evidence')
  self.pin(c)
  return o
 def stage_recovery(self,db,c,corrections,now):
  """Persist a verified recovery proposal, never activate it or clear quarantine."""
  corrections=deepcopy(list(corrections))
  rebuilt=self.replay_corrected(db,c,corrections,now)
  original=self.state_payload(self.load(db,c))
  proposal=dict(head=self.verify_evidence(db,c),original=digest(original),
                corrections=corrections,at=stamp(now).isoformat(),
                rebuilt=self.state_payload(rebuilt))
  db.execute('CREATE TABLE IF NOT EXISTS recovery_proposal (fingerprint TEXT PRIMARY KEY, data TEXT NOT NULL)')
  db.execute('INSERT OR REPLACE INTO recovery_proposal VALUES (?,?)',(c.key,self.seal(c,proposal)))
  self.pin(c)
  return proposal['rebuilt']
 def verify_recovery_proposal(self,db,c):
  row=db.execute('SELECT data FROM recovery_proposal WHERE fingerprint=?',(c.key,)).fetchone()
  if not row: raise ValueError('missing recovery proposal')
  proposal=self.open(c,row[0])
  if proposal['head']!=self.verify_evidence(db,c) or proposal['original']!=digest(self.state_payload(self.load(db,c))):
   raise ValueError('stale recovery proposal')
  rebuilt=self.replay_corrected(db,c,proposal['corrections'],proposal['at'])
  if self.state_payload(rebuilt)!=proposal['rebuilt']: raise ValueError('divergent recovery proposal')
  self.pin(c)
  return rebuilt
 def state_payload(self,o):
  from datetime import date
  last=date.fromisoformat(o.engine.last)
  rows={d:r for d,r in o.engine.rows.items() if (last-date.fromisoformat(d)).days<=15}
  x=dict(rows=rows,last=o.engine.last,streak=min(2,o.engine.streak),clock=o.clock.isoformat())
  return x
 def save(self,db,c,o):
  db.execute('INSERT OR REPLACE INTO state VALUES (1,?,?)',(c.key,self.seal(c,self.state_payload(o))))
 def pin(self,c):
  if Engine(self.provider()).key!=c.key: raise ValueError('configuration changed')
 def run(self,summary,rows,captured,at,battery,solar_limit_w, *, finalize=None):
  out=dict(shadow_only=True,status='unavailable',baseline=None,shadow=None,rolling_trust=None,rolling_planning_range=None)
  try:
   summary,rows,battery=deepcopy((summary,rows,battery)); c=Engine(self.provider()); now=stamp(at).astimezone(timezone.utc)
   base=self.simulate(rows,at,battery,solar_limit_w); out.update(status='baseline_fallback',baseline=base,shadow=base)
   target=(now.astimezone(c.zone).date()+timedelta(days=1)).isoformat(); ref,diag=inspect_v2_reference(summary,target,now)
   if ref is None: return dict(out,reason=diag['reason'])
   if stamp(captured)!=stamp(ref['forecast_v2_generated_at']): raise ValueError('capture mismatch')
   baseline=ref['forecast_v2_kwh']; matches=[r for r in summary['daily_forecast'] if r['date']==target]
   if len(matches)!=1 or not valid(matches[0]['expected_solar_kwh']) or abs(matches[0]['expected_solar_kwh']-baseline)>.005: raise ValueError('daily mismatch')
   floor=now.replace(minute=0,second=0,microsecond=0).isoformat(); project(rows,target,baseline,baseline,c.zone,floor)
   identity=digest([c.key,summary,rows,captured,at,battery,solar_limit_w]); start=now.isoformat()
   with closing(self.connect(c)) as db,db:
    self.setup(db); o=self.load(db,c); old=db.execute('SELECT identity,data FROM captures WHERE fingerprint=? AND day=?',(c.key,target)).fetchone()
    if old:
     if old[0]!=identity: return dict(out,reason='conflicting_capture')
     saved=self.open(c,old[1]); self.pin(c)
     boundary=self.recovery_boundary(db,c)
     if boundary is not None and stamp(saved['start'])<=boundary: return dict(out,reason='pre_recovery_capture')
     if saved['capture_id']!=identity or o.engine.last!=target: return dict(out,reason='old_capture')
     return finalize(self,c,db,saved) if finalize else saved
    event=dict(kind='forecast',day=target,at=at,captured=captured,baseline=baseline)
    result=o.apply(event)
    self.record_evidence(db,c,event)
    candidate=result['prediction']; p=project(rows,target,baseline,candidate,c.zone,floor)
    shadow=self.simulate(p['hourly'],at,battery,solar_limit_w)
    # Validate full corrected day, including hours outside rolling horizon.
    if any(r['solar_power_w']>solar_limit_w for r in p['hourly']): raise ValueError('power limit')
    saved=dict(out,status='projected',shadow=shadow,capture_id=identity,configuration=c.key,calendar_candidate_kwh=candidate,reason=result['reason'],start=start,end=(now+timedelta(hours=24)).isoformat())
    self.save(db,c,o); db.execute('INSERT INTO captures VALUES (?,?,?,?)',(c.key,target,identity,self.seal(c,saved)))
    if finalize: saved=finalize(self,c,db,saved)
    self.pin(c)
   return saved
  except Exception as exc: return dict(out,reason=type(exc).__name__)
 def ingest(self,event,signature):
  try:
   c=Engine(self.provider()); event=deepcopy(event)
   if event.get('kind')!='actual' or not hmac.compare_digest(sign(c.config,event,self.key(c)),signature): raise ValueError('signature')
   with closing(self.connect(c)) as db,db:
    self.setup(db)
    return self.ingest_daily_transaction(db,c,event)
  except Exception: return 'rejected'
 def ingest_daily_transaction(self,db,c,event):
  """Apply an authenticated daily event inside the caller's transaction."""
  o=self.load(db,c)
  # Validate replay timestamps even when the accepted value is unchanged.
  from datetime import date, datetime, time
  day=date.fromisoformat(event['day'])
  if (set(event)!={'kind','day','at','measured','actual','source','final'} or
      event['day']!=day.isoformat() or event['final'] is not True or
      event['source']!=c.config['actual_source'] or not valid(event['actual']) or
      not datetime.combine(day+timedelta(days=1),time(),c.zone)<=stamp(event['measured'])<=stamp(event['at'])):
   raise ValueError('invalid daily evidence')
  previous=o.engine.rows.get(event['day'])
  if previous and previous['eligible']:
   if previous['actual']!=event['actual']: raise ValueError('conflicting daily actual')
   self.pin(c)
   return 'duplicate'
  o.apply(event); self.record_evidence(db,c,event); self.save(db,c,o); self.pin(c)
  return 'accepted'
 def mature(self,event,signature,now):
  c=Engine(self.provider()); event=deepcopy(event)
  if not hmac.compare_digest(sign(c.config,event,self.key(c)),signature): raise ValueError('signature')
  start=stamp(event['start']).astimezone(timezone.utc); end=stamp(event['end']); available=stamp(event['available'])
  if event['kind']!='rolling_actual' or event['source']!=c.config['actual_source'] or event['final'] is not True or not end<=available<=stamp(now) or end-start!=timedelta(hours=24) or not valid(event['actual']): raise ValueError('actual')
  with closing(self.connect(c)) as db,db:
   self.setup(db); matches=[self.open(c,r[0]) for r in db.execute('SELECT data FROM captures WHERE fingerprint=?',(c.key,))]; matches=[r for r in matches if r['start']==start.isoformat()]
   if len(matches)!=1: raise ValueError('missing capture')
   old=db.execute('SELECT data FROM actuals WHERE fingerprint=? AND start=?',(c.key,start.isoformat())).fetchone()
   if old:
    previous=self.open(c,old[0])
    if {k:v for k,v in previous.items() if k!='available'} != {k:v for k,v in event.items() if k!='available'}: raise ValueError('conflicting actual')
    self.pin(c)
    return 'duplicate'
   db.execute('INSERT INTO actuals VALUES (?,?,?)',(c.key,start.isoformat(),self.seal(c,event))); self.pin(c)
  return 'accepted'
 def stats(self,now,prediction):
  c=Engine(self.provider())
  with closing(self.connect(c)) as db,db:
   self.setup(db)
   return self.stats_in_transaction(c,db,now,prediction)
 def stats_in_transaction(self,c,db,now,prediction):
  if not valid(prediction): raise ValueError('prediction')
  now=stamp(now); pairs=[]; last=None; boundary=self.recovery_boundary(db,c)
  for raw, in db.execute('SELECT data FROM captures WHERE fingerprint=? ORDER BY day',(c.key,)):
   f=self.open(c,raw); start=stamp(f['start']); end=stamp(f['end'])
   if boundary is not None and start<=boundary: continue
   if start<now-timedelta(days=90) or end>now or (last and start<last): continue
   a=db.execute('SELECT data FROM actuals WHERE fingerprint=? AND start=?',(c.key,f['start'])).fetchone()
   if not a: continue
   a=self.open(c,a[0]);
   if stamp(a['available'])>now: continue
   pairs.append((f,a)); last=end
  self.pin(c)
  n=len(pairs); out=dict(matured_matches=n,trust_percent=None,planning_range=None,baseline_mae=None,adaptive_mae=None)
  if n:
   errors=[abs(f['shadow']['solar_kwh']-a['actual']) for f,a in pairs]; total=fsum(a['actual'] for f,a in pairs)
   out.update(baseline_mae=fsum(abs(f['baseline']['solar_kwh']-a['actual']) for f,a in pairs)/n,adaptive_mae=fsum(errors)/n)
   if n>=20:
    if total>0: out['trust_percent']=100*max(0,1-fsum(errors)/total)
    radius=sorted(errors)[ceil(.8*n)-1]; out['planning_range']=[max(0,prediction-radius),prediction+radius]
  return out
