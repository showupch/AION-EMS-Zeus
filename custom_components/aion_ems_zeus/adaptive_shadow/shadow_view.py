"""Detached read-only Energy Intelligence data mapping; never publishes HA state."""
from copy import deepcopy
from .engine import valid, Engine, stamp
from .dashboard_daily import provider_outlook
from .dashboard_curves import battery_curve_valid
from .dashboard_learning import learning_details
from .ha_boundary import forecast_inputs
from .controlled_recovery import ControlledRecovery

class ShadowView:
    def __init__(self, root, provider, keys):
        self.provider = provider
        self.pipeline = ControlledRecovery(root, provider, keys)

    def evaluate(self, summary, now, battery, solar_limit_w):
        original = deepcopy(summary)
        result = dict(shadow_only=True, production=original, candidate=None,
                      status='unavailable')
        try:
            config = Engine(self.provider())
            args = forecast_inputs(original, config.config, now, battery, solar_limit_w)
            r = self.pipeline.run(*args)
            if r['status'] != 'projected' or r['configuration'] != config.key or Engine(self.provider()).key != config.key:
                return dict(result, status='baseline_retained')
            s = r['shadow']
            mapping = dict(expected_solar_next_24h_kwh=s['solar_kwh'],
                           expected_consumption_next_24h_kwh=s['home_kwh'],
                           expected_grid_import_next_24h_kwh=s['import_kwh'],
                           expected_grid_export_next_24h_kwh=s['export_kwh'],
                           projected_battery_soc_24h_percent=s['battery_end_percent'],
                           energy_plan={'flexible_surplus_next_24h_kwh':s['flexible_surplus_kwh']},
                           forecast_trust_percent=r['rolling_trust'],
                           rolling_planning_range=r['rolling_planning_range'],
                           matured_matches=r['matured_matches'], forecast_quality_percent=None,
                           curve_start=r['start'], rolling_energy_curve=deepcopy(s['timeline']))
            mapping['learning_details'] = learning_details(r['baseline']['solar_kwh'], s['solar_kwh'], r['matured_matches'], r['rolling_baseline_mae'], r['rolling_adaptive_mae'])
            if not all(valid(mapping[k]) for k in ('expected_solar_next_24h_kwh','expected_consumption_next_24h_kwh','expected_grid_import_next_24h_kwh','expected_grid_export_next_24h_kwh')):
                raise ValueError('invalid projection')
            mapping['provider_outlook'] = provider_outlook(original.get('daily_forecast'), stamp(now).astimezone(config.zone).date())
            mapping['daily_accuracy'] = deepcopy(r['daily_accuracy'])
            if Engine(self.provider()).key != config.key or not battery_curve_valid(mapping, battery):
                return result
            return dict(result,status='shadow_ready',candidate=mapping,capture_id=r['capture_id'])
        except Exception:
            return result
