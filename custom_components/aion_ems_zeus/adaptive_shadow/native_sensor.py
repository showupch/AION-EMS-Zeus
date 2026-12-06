"""Single-read native forecast sensor contract; official V2 only."""
from copy import deepcopy

FORECAST_FIELDS = ('forecast_engine_mode', 'method', 'confidence', 'confidence_label', 'confidence_factors', 'forecast_quality', 'solar_range_next_24h', 'solar_range_following_24h', 'forecast_curve_24h', 'surplus_windows', 'risk_flags', 'weather', 'raw_expected_solar_next_24h_kwh', 'raw_expected_solar_following_24h_kwh', 'expected_solar_next_24h_kwh', 'expected_solar_following_24h_kwh', 'adaptive_correction', 'contextual_calibration', 'energy_plan', 'expected_consumption_next_24h_kwh', 'expected_consumption_following_24h_kwh', 'expected_grid_import_next_24h_kwh', 'expected_grid_export_next_24h_kwh', 'projected_battery_soc_24h_percent', 'projected_battery_soc_48h_percent', 'daily_forecast', 'forecast_horizon_hours', 'rolling_horizon', 'rolling_horizon_started_at', 'best_surplus_window', 'recommendations', 'summary', 'limitations', 'safety', 'recorder_safe')

def native_snapshot(summary):
    data = deepcopy(summary)
    return data.get("status"), {key: data.get(key) for key in FORECAST_FIELDS}
