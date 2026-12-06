"""Pure snapshot assembly for the read-only Forecast Lab."""
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .const import VERSION
from .v3_diagnostic_publication import AUDITS, bounded_attributes, lab_payload, production_evidence, safe_audit
from .v3_publication_cache import FrozenDict, FrozenList, Publication, freeze


@dataclass(frozen=True, slots=True)
class DiagnosticInputs:
    observed: datetime
    state: str
    latitude: float
    longitude: float
    zone: str
    irr_entity: str | None
    arrays: FrozenList
    details: FrozenDict
    weather_archive: FrozenList
    weather_archive_status: str
    dc_hour_archive: FrozenList
    irr_samples: FrozenList
    irr_hours: FrozenList
    irr_pairs: FrozenList
    irr_archive_status: str
    raw_dc_captures: FrozenList
    raw_dc_status: str
    dc_match_rows: FrozenList
    dc_match_status: str
    daily_forecasts: FrozenList
    actual_rows_cache: FrozenList
    irr_diagnostics: FrozenDict


# RC1 scalar presentation contract. Arbitrary diagnostic details are never
# copied to the public entity, even when a producer adds a field later.
PUBLIC_DETAIL_FIELDS = frozenset("""
    target_date_utc target_date_local forecast_v3_kwh assumed_pr geometry_source
    dc_observed_at_utc total_capacity_kwp weather_provider retrieved_at_utc
    forecast_issue_time_verified hourly_rows_accepted local_timezone note
    primary_view_kwh primary_view_provider primary_view_status primary_view_fallback
    daily_archive_storage snapshot_storage daily_archive_count snapshot_count
    pairing_retry_remaining pairing_retry_last_reason error_type weather_failure_classification
""".split())


def build_publication(inputs, audits):
    details = inputs.details
    attrs = {"mode": "read_only_shadow", "v2_unchanged": True,
             "production_applied": False, "control_permission": False,
             "accuracy_validated": False}
    attrs.update(weather_archive_status=inputs.weather_archive_status,
                 weather_archive_capture_count=len(inputs.weather_archive),
                 weather_archive_hour_count=sum(len(c["rows"]) for c in inputs.weather_archive),
                 weather_archive_latest_utc=inputs.weather_archive[-1]["retrieved_at_utc"] if inputs.weather_archive else None)
    def evidence():
        from .v3_evidence_inventory import inventory
        return inventory(inputs.weather_archive, details.get("actual_comparison"), inputs.dc_hour_archive)
    def regimes():
        from .v3_weather_regimes import summarize
        return summarize(inputs.weather_archive, inputs.latitude, inputs.longitude,
                         inputs.zone, details.get("target_date_local"))
    actual = details.get("actual_comparison") or {}
    attrs["historical_evidence_audit"] = audits.get(
        "inventory", (inputs.weather_archive,),
        (len(inputs.dc_hour_archive), actual.get("authoritative_actual_days"),
         actual.get("compared_days"), actual.get("paired_days"),
         actual.get("authoritative_actuals_without_eligible_forecast")),
        lambda: safe_audit("historical_evidence_audit", evidence),
    )
    attrs["weather_regime_audit"] = safe_audit("weather_regime_audit", regimes)
    def provider_accuracy():
        from .v3_provider_accuracy import audit
        return audit(inputs.weather_archive, inputs.irr_samples, inputs.irr_entity, inputs.observed, inputs.latitude, inputs.longitude, hourly=inputs.irr_hours, pairs=inputs.irr_pairs)
    attrs["provider_accuracy_audit"] = audits.get(
        "provider_accuracy", (inputs.weather_archive, inputs.irr_hours, inputs.irr_pairs),
        (inputs.irr_entity, inputs.latitude, inputs.longitude),
        lambda: safe_audit("provider_accuracy_audit", provider_accuracy),
    )
    def provider_weights():
        from .v3_provider_weights import audit
        return audit(inputs.irr_pairs, inputs.irr_entity, inputs.observed, inputs.zone)
    attrs["provider_weight_audit"] = safe_audit("provider_weight_audit", provider_weights)
    def physical_calibration():
        from .v3_physical_calibration_audit import audit
        arrays = inputs.arrays
        return audit(inputs.dc_hour_archive, arrays, inputs.observed)
    attrs["physical_calibration_audit"] = safe_audit("physical_calibration_audit", physical_calibration)
    attrs["irradiance_archive_status"] = inputs.irr_archive_status
    attrs["irradiance_archive_hour_count"] = len(inputs.irr_hours)
    attrs["provider_error_archive_count"] = len(inputs.irr_pairs)
    from .v3_raw_dc_archive import summary as raw_dc_summary
    attrs["raw_dc_forecast_audit"] = safe_audit("raw_dc_forecast_audit", lambda: raw_dc_summary(inputs.raw_dc_captures, inputs.raw_dc_status))
    from .v3_dc_match_archive import summary as dc_match_summary
    attrs["raw_dc_match_audit"] = safe_audit("raw_dc_match_audit", lambda: dc_match_summary(inputs.dc_match_rows, inputs.dc_match_status))
    def kalman():
        from .v3_kalman_audit import audit
        from .v3_dc_match_archive import fingerprint
        arrays = inputs.arrays
        primary = next((c.get("source") for c in reversed(inputs.weather_archive) if c.get("source_name") == "Opendata Weather"), None)
        geometry = fingerprint(arrays, inputs.latitude, inputs.longitude) if arrays else None
        return audit(inputs.irr_pairs, inputs.dc_match_rows, inputs.irr_entity, primary, geometry, inputs.observed, inputs.zone)
    attrs["kalman_bias_audit"] = safe_audit("kalman_bias_audit", kalman)
    def uncertainty():
        from .v3_uncertainty_audit import audit
        return audit(details, attrs["provider_accuracy_audit"], attrs["raw_dc_match_audit"],
                     attrs["weather_regime_audit"], attrs["kalman_bias_audit"])
    attrs["forecast_uncertainty_audit"] = safe_audit("forecast_uncertainty_audit", uncertainty)
    from .v3_forward_validation import audit as forward_audit
    attrs["forward_validation_audit"] = safe_audit("forward_validation_audit", lambda: forward_audit(inputs.daily_forecasts, inputs.actual_rows_cache, inputs.observed.astimezone(ZoneInfo(inputs.zone)).date(), inputs.zone))
    attrs["backend_version"] = VERSION
    # Small scalar metadata remains directly accessible to automations.
    for key, value in details.items():
        if key in PUBLIC_DETAIL_FIELDS and (isinstance(value, (str, int, float, bool)) or value is None):
            attrs[key] = value if not isinstance(value, str) else value[:240]
    # Preserve compact diagnostics without exposing multi-day arrays.
    for key in ("dc_observation", "orientation_sunny_test",
                "meteoswiss_comparison", "configured_secondary_comparison", "actual_comparison",
                "orientation_diagnostics", "weather_rejection", "latest_v2_pairing"):
        value = details.get(key)
        if isinstance(value, dict):
            attrs[key] = {
                k: (v[:240] if isinstance(v, str) else v)
                for k, v in value.items()
                if v is None or isinstance(v, (str, int, float, bool))
            }
            if key == "actual_comparison":
                for count_key in ("snapshot_count_checked", "authoritative_actual_days",
                                  "eligible_forecasts_without_authoritative_actual",
                                  "authoritative_actuals_without_eligible_forecast",
                                  "non_authoritative_actual_rows", "actual_rows_missing_source",
                                  "fresh_authoritative_days", "cached_authoritative_days"):
                    if isinstance(value.get(count_key), int):
                        attrs["actual_" + count_key] = value[count_key]
                attrs["paired_forecast_history"] = value.get("paired_history", [])[-14:]
                counts = value.get("snapshot_rejection_counts")
                if isinstance(counts, dict):
                    attrs["actual_snapshot_rejection_counts"] = {
                        k: v for k, v in counts.items() if isinstance(v, int)
                    }
            attrs[key + "_details_in_store"] = True
    for key in ("dc_hourly_history", "hourly_dc_comparison"):
        value = details.get(key)
        if isinstance(value, dict):
            attrs[key] = {
                k: (v[:160] if isinstance(v, str) else v)
                for k, v in value.items()
                if v is None or isinstance(v, (str, int, float, bool))
            }
            attrs[key + "_full_data_omitted_from_recorder"] = True
    # Compact per-array daily totals for the read-only V3 Lab graph.
    # No hourly arrays or stored snapshot payloads enter Recorder.
    arrays = details.get("primary_view_arrays", details.get("array_forecasts"))
    if isinstance(arrays, list):
        summary = []
        for item in arrays[:8]:
            if not isinstance(item, dict):
                continue
            try:
                forecast = float(item.get("forecast_kwh"))
                if not (0 <= forecast < 100000):
                    continue
            except (TypeError, ValueError, OverflowError):
                continue
            summary.append({
                "name": str(item.get("name") or "PV array")[:60],
                "forecast_kwh": round(forecast, 3),
            })
        attrs["array_forecasts_summary"] = summary
    for key in ("array_forecasts", "hourly_array_forecasts",
                "latest_snapshot", "rejections"):
        value = details.get(key)
        if isinstance(value, (list, dict)):
            attrs[key + "_item_count"] = len(value)
            attrs[key + "_full_data_omitted_from_recorder"] = True
    outlook=details.get("primary_view_outlook", details.get("seven_day_outlook"))
    if isinstance(outlook,list):
        attrs["seven_day_outlook"]=outlook[:7]
    attrs["daily_archive_preview"] = [{k:r.get(k) for k in ("target_date_local","retrieved_at_utc","forecast_v2_kwh","forecast_v3_kwh")} for r in inputs.daily_forecasts[-3:]]
    sampling = inputs.irr_diagnostics
    if isinstance(sampling, dict):
        attrs["local_irradiance_sampling"] = sampling
    chart = details.get("local_weather_chart")
    if isinstance(chart, dict):
        chart_day = date.fromisoformat(chart["date"])
        attrs["local_weather_chart"] = {
            **chart, "observed": irradiance_hours(inputs.observed, inputs.zone, inputs.irr_entity, inputs.irr_samples, day=chart_day),
        }
        observed = dict(attrs["local_weather_chart"]["observed"])
        for provider in ("open_meteo", "secondary"):
            predicted = dict(chart.get(provider, []))
            common = sorted(observed.keys() & predicted.keys())
            attrs["irradiance_" + provider + "_matched_hours"] = len(common)
            attrs["irradiance_" + provider + "_observed_wh_m2"] = round(sum(observed[k] for k in common), 2) if common else None
            attrs["irradiance_" + provider + "_forecast_wh_m2"] = round(sum(predicted[k] for k in common), 2) if common else None
    # Hard upper bound for unusual future diagnostics; HA Recorder's
    # state-attribute limit is 16,384 bytes.
    lab = lab_payload(attrs)
    if isinstance(details.get("error_message"), str):
        lab["error_message"] = details["error_message"][:240]
    if "local_irradiance_sampling" in attrs:
        attrs["local_irradiance_sampling"] = {
            key: value for key, value in attrs["local_irradiance_sampling"].items()
            if key != "raw_state"
        }
    if "local_weather_chart" in attrs:
        attrs["local_weather_chart"] = {
            key: attrs["local_weather_chart"][key] for key in (
                "date", "hours", "open_meteo", "secondary", "observed"
            ) if key in attrs["local_weather_chart"]
        }
    public = bounded_attributes(attrs)
    if any((public.get(key) or {}).get("status") == "diagnostic_error" for key in AUDITS):
        raise ValueError("Diagnostic audit did not complete")
    return Publication(inputs.state, freeze(public), freeze(lab),
                       freeze(production_evidence(lab)), inputs.observed.isoformat())



def irradiance_hours(now, zone, entity, samples, *, day=None):
    from math import isfinite
    zone = ZoneInfo(zone)
    local_start = datetime.combine(day or now.astimezone(zone).date(), datetime.min.time(), tzinfo=zone)
    start = local_start.astimezone(timezone.utc)
    next_day = (local_start + timedelta(days=1)).astimezone(timezone.utc)
    buckets = {}
    for row in samples:
        try:
            if not entity or row[0] != entity: continue
            t = datetime.fromisoformat(row[1])
            v = float(row[2])
            if not start <= t <= now or t >= next_day or not isfinite(v) or not 0 <= v <= 1500: continue
            minute = int((t-start).total_seconds()//60)
            buckets.setdefault(minute//60, {})[minute] = v
        except (TypeError, ValueError, IndexError, OverflowError):
            continue
    return [[h+1, round(sum(vals.values())/len(vals),1)] for h,vals in sorted(buckets.items())
            if len(vals)>=55 and start+timedelta(hours=h+1)<=now]


def prepare_irradiance_archive(now, entity, samples, previous_hours, previous_pairs, weather, lat, lon):
    """Run the existing observation/retention path without accessing HA in the worker."""
    from .v3_irradiance_archive import observations, retain
    from .v3_provider_accuracy import audit

    hours = retain(previous_hours, observations(samples, entity, now), now)
    new_pairs = []
    audit(weather, [], entity, now, lat, lon, hourly=hours, pairs=previous_pairs, new_pairs=new_pairs)
    return freeze(hours), freeze(retain(previous_pairs, new_pairs, now))
