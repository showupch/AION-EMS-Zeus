"""Offline rolling evidence ledger. Signed events; exact UTC horizon matching."""
import sqlite3,json,hmac,hashlib
from contextlib import closing
from datetime import timedelta,timezone
from math import fsum,ceil
from .engine import Engine,stamp,valid
from .hardened import sign

def utc(s): return stamp(s).astimezone(timezone.utc)
class Evidence:
 def __init__(self,path,config,key):
  self.path=path; self.cfg=Engine(config); self.key=key
  if not isinstance(key,bytes) or len(key)<32: raise ValueError('key')
  with closing(sqlite3.connect(path)) as db:
   db.execute('CREATE TABLE IF NOT EXISTS evidence (fingerprint TEXT,start TEXT, forecast TEXT NOT NULL, actual TEXT, PRIMARY KEY(fingerprint,start))'); db.commit()
 def verify(self,event,signature):
  if not isinstance(signature,str) or not hmac.compare_digest(sign(self.cfg.config,event,self.key),signature): raise ValueError('signature')
 def capture(self,event,signature,now):
  self.verify(event,signature); start=utc(event['start']); end=utc(event['end']); captured=utc(event['captured'])
  if event['kind']!='rolling_forecast' or not captured<=utc(now)<=start or end-start!=timedelta(hours=24) or start-captured>timedelta(minutes=30) or not all(valid(event[k]) for k in ('baseline','prediction')): raise ValueError('forecast')
  raw=json.dumps(event,sort_keys=True,allow_nan=False)
  with closing(sqlite3.connect(self.path)) as db,db:
   db.execute('BEGIN IMMEDIATE'); old=db.execute('SELECT forecast FROM evidence WHERE fingerprint=? AND start=?',(self.cfg.key,start.isoformat())).fetchone()
   if old:
    if old[0]!=raw: raise ValueError('conflicting capture')
    return json.loads(old[0])
   db.execute('INSERT INTO evidence VALUES (?,?,?,NULL)',(self.cfg.key,start.isoformat(),raw)); return event
 def mature(self,event,signature,now):
  self.verify(event,signature); start=utc(event['start']); end=utc(event['end']); available=utc(event['available'])
  if event['kind']!='rolling_actual' or event['source']!=self.cfg.config['actual_source'] or event['final'] is not True or not end<=available<=utc(now) or end-start!=timedelta(hours=24) or not valid(event['actual']): raise ValueError('actual')
  raw=json.dumps(event,sort_keys=True,allow_nan=False)
  with closing(sqlite3.connect(self.path)) as db,db:
   db.execute('BEGIN IMMEDIATE'); row=db.execute('SELECT actual FROM evidence WHERE fingerprint=? AND start=?',(self.cfg.key,start.isoformat())).fetchone()
   if row is None: raise ValueError('missing forecast')
   if row[0] is not None and row[0]!=raw: raise ValueError('conflicting actual')
   db.execute('UPDATE evidence SET actual=? WHERE fingerprint=? AND start=?',(raw,self.cfg.key,start.isoformat()))
 def stats(self,now,prediction):
  if not valid(prediction): raise ValueError('prediction')
  now=utc(now); pairs=[]; last=None
  with closing(sqlite3.connect(self.path)) as db:
   for f,a in db.execute('SELECT forecast,actual FROM evidence WHERE fingerprint=? AND actual IS NOT NULL ORDER BY start',(self.cfg.key,)):
    f,a=json.loads(f),json.loads(a); start=utc(f['start']); end=utc(f['end'])
    if start<now-timedelta(days=90) or utc(a['available'])>now or (last is not None and start<last): continue
    pairs.append((f,a)); last=end
  n=len(pairs); out=dict(horizon='rolling_24h',matured_matches=n,trust_percent=None,planning_range=None,baseline_mae=None,adaptive_mae=None)
  if not n:return out
  errors=[abs(f['prediction']-a['actual']) for f,a in pairs]; total=fsum(a['actual'] for f,a in pairs)
  out.update(baseline_mae=fsum(abs(f['baseline']-a['actual']) for f,a in pairs)/n,adaptive_mae=fsum(errors)/n)
  if n>=20:
   if total>0:out['trust_percent']=100*max(0,1-fsum(errors)/total)
   radius=sorted(errors)[ceil(.8*n)-1];out['planning_range']=[max(0,prediction-radius),prediction+radius]
  return out
