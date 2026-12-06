"""Diagnostic scenario spread, not a calibrated prediction interval."""
from math import isfinite


def audit(details, accuracy, dc, regimes, kalman):
    out = dict(status='awaiting_provider_scenarios', mode='read_only_shadow',
               learning_enabled=False, production_applied=False, control_permission=False,
               accuracy_validated=False, target_date=details.get('target_date_local'),
               scenario_range_kwh=None, prediction_interval_kwh=None,
               matched_radiation_hours=accuracy.get('matched_hours', 0),
               matched_dc_comparisons=dc.get('comparison_count', 0),
               kalman_state_sigma_available=any(r.get('candidate_sigma') is not None for r in kalman.get('sources', [])),
               regime_disagreement=None,
               note='Scenario spread is not a probability interval; Kalman state sigma is not forecast uncertainty. No fitting or application.')
    a, b = details.get('forecast_v3_kwh'), details.get('primary_view_kwh')
    comparison = details.get('meteoswiss_comparison') or {}
    if (out['target_date'] and comparison.get('target_date_local') == out['target_date']
            and comparison.get('status') == 'aligned' and details.get('primary_view_fallback') is False
            and details.get('primary_view_status') == 'experimental'
            and all(type(v) in (int, float) and isfinite(v) and v >= 0 for v in (a,b))):
        out.update(status='scenario_range_available', scenario_range_kwh=[round(min(a,b),3),round(max(a,b),3)],
                   scenario_spread_kwh=round(abs(a-b),3), scenario_kind='unvalidated_provider_scenarios')
    if regimes.get('target_date') == out['target_date']:
        names = {'open_meteo_direct_api', comparison.get('source')}
        labels = {r.get('source'):r.get('dominant_available_daylight_regime') for r in regimes.get('sources',[]) if r.get('source') in names and r.get('radiation_used') is True}
        if len(labels)==2 and all(v in ('clear_sky','partly_cloudy','overcast','fog_reported','precipitation','mixed') for v in labels.values()):
            out['regime_disagreement'] = len(set(labels.values())) > 1
    return out
