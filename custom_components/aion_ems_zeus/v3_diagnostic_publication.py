"""Bounded publication of independent read-only diagnostic summaries."""
import json
import logging

_LOGGER = logging.getLogger(__name__)
AUDITS = ('historical_evidence_audit', 'weather_regime_audit', 'provider_accuracy_audit', 'provider_weight_audit', 'physical_calibration_audit', 'raw_dc_forecast_audit', 'raw_dc_match_audit', 'kalman_bias_audit', 'forecast_uncertainty_audit', 'forward_validation_audit')

def safe_audit(name, calculate):
    try:
        return calculate()
    except Exception as exc:
        _LOGGER.exception('Zeus diagnostic %s failed', name)
        return dict(status='diagnostic_error', error_type=type(exc).__name__,
                    mode='read_only_shadow', learning_enabled=False,
                    production_applied=False, control_permission=False, accuracy_validated=False)

def bounded_attributes(attrs, limit=12000):
    attrs = dict(attrs)
    def size():
        return len(json.dumps(attrs, ensure_ascii=True, default=str).encode('utf-8'))
    if size() <= limit:
        return attrs
    attrs['diagnostics_truncated_for_recorder'] = True
    # Remove bulky optional histories before compact operational diagnostics.
    for key in ('paired_forecast_history', 'local_weather_chart', 'seven_day_outlook',
                'daily_archive_preview', 'array_forecasts_summary', 'actual_snapshot_rejection_counts'):
        if size() <= limit: return attrs
        attrs.pop(key, None)
    protected = set(AUDITS) | {'backend_version', 'irradiance_archive_status', 'irradiance_archive_hour_count', 'provider_error_archive_count', 'latest_v2_pairing', 'mode', 'v2_unchanged',
        'production_applied', 'control_permission', 'accuracy_validated', 'diagnostics_truncated_for_recorder'}
    for key in sorted(set(attrs)-protected, key=lambda k: len(json.dumps(attrs[k], default=str)), reverse=True):
        if size() <= limit: return attrs
        attrs.pop(key)
    # Unusual installations with many providers: explicitly report omitted summaries.
    for key in AUDITS:
        value = attrs.get(key)
        if isinstance(value, dict) and isinstance(value.get('sources'), list):
            value = dict(value, sources=list(value['sources']))
            attrs[key] = value
            while value['sources'] and size() > limit:
                value['sources'].pop()
                value['sources_truncated_for_recorder'] = True
    return attrs


LAB_KEYS = ("backend_version", "target_date_local", "primary_view_kwh", "primary_view_provider",
            "primary_view_status", "primary_view_fallback", "total_capacity_kwp", "snapshot_count",
            "actual_comparison", "meteoswiss_comparison", "configured_secondary_comparison",
            "dc_hourly_history", "hourly_dc_comparison", "local_weather_chart",
            "local_irradiance_sampling", "array_forecasts_summary", "seven_day_outlook",
            "paired_forecast_history")

def lab_payload(attrs):
    """Copy only the existing Lab display fields before Recorder pruning."""
    from copy import deepcopy
    return {key: deepcopy(attrs[key]) for key in LAB_KEYS if key in attrs}

def production_evidence(cached):
    """Project bounded weather and verified V2 matches from the cached Lab payload."""
    comparison = cached.get("actual_comparison") or {}
    chart = cached.get("local_weather_chart")
    return {
        "irradiance": {key: chart[key] for key in (
            "date", "hours", "open_meteo", "secondary", "observed",
        ) if key in chart} if isinstance(chart, dict) else None,
        "comparison": {
            key: comparison[key] for key in ("paired_days", "v2_mae", "v2_rmse", "v2_bias")
            if key in comparison
        },
        "history": [
            {key: row.get(key) for key in ("date_local", "actual_kwh", "v2_kwh")}
            for row in (cached.get("paired_forecast_history") or comparison.get("paired_history") or [])[-14:]
        ],
    }
