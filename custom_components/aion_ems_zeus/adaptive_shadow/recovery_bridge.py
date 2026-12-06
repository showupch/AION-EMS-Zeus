"""Offline conservative measurement preflight; never clears quarantine."""
from datetime import timedelta, timezone
from .engine import Engine, stamp, valid
from .recorder_bridge import RecorderProtected, counter_intervals
from .rolling_actual import rolling_event

class RecoveryBridge(RecorderProtected):
    def _preflight(self, start, end, now, rows, counters):
        c = Engine(self.provider())
        def utc(t): return stamp(t).astimezone(timezone.utc)
        s,e,n = map(utc,(start,end,now))
        if e-s != timedelta(hours=24): raise ValueError('horizon')
        rows = list(rows)
        if counters:
            rows = counter_intervals(rows,c.config['actual_source'],now)
        cursor=s; missing=False
        for row in rows:
            a,b,t=map(utc,(row['start'],row['end'],row['available']))
            if not s<=a<b<=e or a<cursor or not b<=t<=n:
                raise ValueError('invalid interval')
            if row['source']!=c.config['actual_source'] or not valid(row['energy_kwh']):
                raise ValueError('invalid evidence')
            if row['final'] is not True or a>cursor: missing=True
            cursor=b
        return c, rows, missing or cursor!=e or n<e

    def _mature(self,start,end,now,rows,counters):
        # Invalid evidence still follows the inherited quarantine path.
        try:
            c,intervals,missing=self._preflight(start,end,now,rows,counters)
        except Exception:
            with self.guard():
                raise
        if missing:
            # Check existing quarantine and configuration under the normal lock.
            with self.guard() as (_, pinned):
                if pinned.key!=c.key: raise ValueError('configuration changed')
            return 'deferred'
        with self.guard() as (p,pinned):
            if pinned.key!=c.key: raise ValueError('configuration changed')
            event,sig=rolling_event(pinned.config,start,end,now,intervals,p.key(pinned))
            p.mature(event,sig,now)
        return 'accepted'

    def mature_intervals(self,start,end,now,intervals):
        return self._mature(start,end,now,intervals,False)

    def mature_counters(self,start,end,now,samples):
        return self._mature(start,end,now,samples,True)
