"""Persistent provisional revision history; never authorizes learning or finality."""
from contextlib import closing
import json
import sqlite3
from datetime import timedelta
from .ha_recorder import utc
from .engine import valid
from .provisional_recorder import revision


class ProvisionalLedger:
    def __init__(self, path, scope):
        if not isinstance(scope, str) or not scope.strip():
            raise ValueError('missing installation/configuration scope')
        self.path, self.scope = path, scope
        with closing(self._connect()) as db, db:
            db.execute('''CREATE TABLE IF NOT EXISTS provisional_revisions (
                scope TEXT, source TEXT, start TEXT, end TEXT, seq INTEGER,
                observed TEXT NOT NULL, digest TEXT NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY(scope,source,start,end,seq))''')

    def _connect(self):
        return sqlite3.connect(self.path, timeout=10)

    def record(self, rows):
        if len(rows) != 24:
            raise ValueError('incomplete window')
        source = rows[0]['source']
        start = utc(rows[0]['start'])
        observed = utc(rows[0]['available'])
        end = start + timedelta(days=1)
        if not isinstance(source,str) or not source.startswith('sensor.') or observed < end or any((start.minute,start.second,start.microsecond)):
            raise ValueError('invalid window')
        normalized = []
        for i, row in enumerate(rows):
            a = start + timedelta(hours=i)
            b = a + timedelta(hours=1)
            if (row['source'] != source or row.get('final') is not False or
                utc(row['start']) != a or utc(row['end']) != b or
                utc(row['available']) != observed or not valid(row['energy_kwh'])):
                raise ValueError('invalid provisional bucket')
            normalized.append(dict(source=source,start=a.isoformat(),end=b.isoformat(),available=observed.isoformat(),final=False,energy_kwh=float(row['energy_kwh'])))
        key = (self.scope,source,start.isoformat(),end.isoformat())
        fingerprint = revision(normalized)
        db = self._connect()
        try:
            with db:
                db.execute('BEGIN IMMEDIATE')
                last = db.execute('SELECT seq,observed,digest FROM provisional_revisions WHERE scope=? AND source=? AND start=? AND end=? ORDER BY seq DESC LIMIT 1',key).fetchone()
                if last:
                    if observed < utc(last[1]) or (observed == utc(last[1]) and fingerprint != last[2]):
                        raise ValueError('stale or conflicting observation')
                    if fingerprint == last[2]:
                        # Advance freshness even when content is unchanged.
                        db.execute('UPDATE provisional_revisions SET observed=? WHERE scope=? AND source=? AND start=? AND end=? AND seq=?',(observed.isoformat(),*key,last[0]))
                        return 'unchanged',last[0]
                seq = last[0]+1 if last else 1
                db.execute('INSERT INTO provisional_revisions VALUES (?,?,?,?,?,?,?,?)',(*key,seq,observed.isoformat(),fingerprint,json.dumps(normalized,allow_nan=False)))
                return ('corrected' if last else 'new'),seq
        finally:
            db.close()

    def pending_corrections(self):
        """Return latest corrected windows for review, never finality authority.

        Repeatable across restart; consumers must not treat enumeration as an ack.
        """
        with closing(self._connect()) as db:
            rows = db.execute('''SELECT p.source,p.start,p.end,p.seq,p.observed,p.digest,p.payload
                FROM provisional_revisions p WHERE p.scope=? AND p.seq>1
                AND p.seq=(SELECT MAX(q.seq) FROM provisional_revisions q
                    WHERE q.scope=p.scope AND q.source=p.source AND q.start=p.start AND q.end=p.end)
                ORDER BY p.start,p.source,p.end''', (self.scope,)).fetchall()
        return tuple(dict(source=s,start=a,end=b,sequence=n,observed=o,digest=d,
                          rows=json.loads(payload)) for s,a,b,n,o,d,payload in rows)
