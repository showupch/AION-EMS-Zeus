"""Offline boundary for .748 daily_forecast snapshots. Never publishes to Zeus."""
from copy import deepcopy
from datetime import timedelta
from .engine import Engine, stamp, valid
from .hardened import Hardened

class ShadowAdapter:
    def __init__(self, root, config_provider, key_provider):
        self.config_provider = config_provider
        self.store = Hardened(root, config_provider, key_provider)

    def capture(self, summary, captured, at):
        # No rolling totals or raw/alternative forecasts accepted as substitutes.
        try:
            config = Engine(self.config_provider())
            target = (stamp(at).astimezone(config.zone).date()+timedelta(days=1)).isoformat()
            rows = [r for r in summary['daily_forecast'] if r['date']==target]
            if len(rows)!=1 or not valid(rows[0]['expected_solar_kwh']):
                raise ValueError('missing or ambiguous calendar forecast')
            baseline = rows[0]['expected_solar_kwh']
            # Do not submit early/late/invalid captures to the durable latch.
            cutoff = config.cutoff(stamp(target+'T00:00:00+00:00').date())
            if not cutoff-timedelta(hours=24)<=stamp(captured)<=stamp(at)<=cutoff:
                raise ValueError('invalid capture window')
            event=dict(kind='forecast',day=target,at=at,captured=captured,baseline=baseline)
        except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
            return dict(status='invalid_snapshot',shadow_only=True)
        result,status=self.store.apply(event)
        return dict(status=status,shadow_only=True,target=target,baseline_kwh=baseline,
                    candidate_kwh=result['prediction'] if result else None,
                    weight=result['weight'] if result else 0,
                    reason=result['reason'] if result else 'unavailable')

    def ingest(self,event,signature):
        if not isinstance(event,dict) or event.get('kind')!='actual':
            return 'invalid_actual'
        return self.store.apply(deepcopy(event),signature)[1]
