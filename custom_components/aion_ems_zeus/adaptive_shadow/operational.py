"""Offline transactional checkpoint. Local trusted filesystem; no HA integration."""
import sqlite3, json, hashlib, datetime as dt
from contextlib import closing
from .engine import Engine, valid, stamp
from .lifecycle import Lifecycle, require

class Store:
    def __init__(self,path,config_provider,verify_actual):
        self.path=path; self.config_provider=config_provider; self.verify_actual=verify_actual
    def apply(self,event):
        with closing(sqlite3.connect(self.path,timeout=10)) as db:
            db.execute('PRAGMA synchronous=FULL')
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT, digest TEXT)')
            o=Lifecycle(self.config_provider()); status='new'
            row=db.execute('SELECT payload,digest FROM state WHERE id=1').fetchone()
            if row:
                try:
                    raw,digest=row; require(len(raw)<=65536 and hashlib.sha256(raw.encode()).hexdigest()==digest)
                    s=json.loads(raw); require(set(s)=={'version','key','rows','last','streak','clock'} and type(s['version']) is int and s['version']==1 and s['key']==o.engine.key)
                    require(type(s['rows']) is dict and len(s['rows'])<=16 and type(s['streak']) is int and 0<=s['streak']<=2)
                    last=dt.date.fromisoformat(s['last']); require(s['last']==last.isoformat() and max(s['rows'])==s['last'])
                    clock=stamp(s['clock']); require(clock>=o.engine.cutoff(last))
                    for day,r in s['rows'].items():
                        d=dt.date.fromisoformat(day); require(day==d.isoformat() and 0<=(last-d).days<=15)
                        require(set(r)=={'actual','baseline','candidate','eligible','historical'} and type(r['eligible']) is bool and r['historical'] is False)
                        require(valid(r['baseline']) and valid(r['candidate']) and (valid(r['actual']) if r['eligible'] else r['actual'] is None))
                    o.engine.rows=s['rows']; o.engine.last=s['last']; o.engine.streak=s['streak']; o.clock=clock; status='restored'
                except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
                    o=Lifecycle(self.config_provider()); status='reset'
            if event['kind']=='actual':
                require(self.verify_actual(o.engine.config,dict(event)) is True)
            result=o.apply(event)
            last=dt.date.fromisoformat(o.engine.last)
            rows={d:r for d,r in o.engine.rows.items() if (last-dt.date.fromisoformat(d)).days<=15}
            raw=json.dumps(dict(version=1,key=o.engine.key,rows=rows,last=o.engine.last,streak=min(2,o.engine.streak),clock=o.clock.isoformat()),sort_keys=True,allow_nan=False)
            require(len(raw)<=65536)
            require(Engine(self.config_provider()).key==o.engine.key)
            db.execute('INSERT OR REPLACE INTO state VALUES (1,?,?)',(raw,hashlib.sha256(raw.encode()).hexdigest())); db.commit()
            return result,status
