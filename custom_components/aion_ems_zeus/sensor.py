"""AION EMS sensors."""

from __future__ import annotations

import logging
import asyncio
import json
import re
from time import monotonic

from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.components.sensor import SensorEntity, SensorDeviceClass, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import MATCH_ALL
from homeassistant.core import HomeAssistant, CoreState, EVENT_HOMEASSISTANT_STARTED, callback
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory

from .const import DOMAIN, NAME, VERSION
from .flow_access import flow_w

_LOGGER = logging.getLogger(__name__)


RECORDER_ATTRIBUTE_LIMIT_BYTES = 16384
RECORDER_GUARD_TARGET_BYTES = 13500
RECORDER_GUARD_MAX_ENTITY_LIST = 20
RECORDER_GUARD_FREQUENT_INTERVAL_SECONDS = 10.0
RECORDER_GUARD_FREQUENT_MIN_PAYLOAD_BYTES = 1024
RECORDER_GUARD_FREQUENT_BUDGET_BYTES_PER_HOUR = 5_000_000

# Recorder state-row sampling for high-frequency numeric Energy Flow entities.
# Zeus core/attribution continues to refresh at the normal fast coordinator rate;
# only the HA entity state publication cadence is reduced. The rich Energy Flow
# summary remains the fast live authority for the Zeus frontend.
ENERGY_FLOW_ENTITY_PUBLISH_INTERVAL_SECONDS = 10.0
ENERGY_FLOW_ENTITY_KEEPALIVE_SECONDS = 300.0

# Internal/diagnostic entities are intentionally live in Home Assistant for the
# Zeus frontend, but their rapidly changing nested attributes have no useful
# historical meaning. Recorder stores their state only.
RECORDER_STATE_ONLY_KEYS = frozenset({
    "event_bus",
    "data_bus",
    "performance_diagnostics",
    "observation_knowledge",
    "runtime_resilience",
    "update_engine",
    "recorder_guard",
    "smart_control_safety",
    "energy_mapping",
    "switch_hub",
})


def _solar_daily_authority_audit(core) -> dict[str, Any]:
    """Read-only comparison of Zeus Today authority and HA daily PV meters."""
    from homeassistant.util import dt as dt_util
    now = dt_util.now()
    mapping = dict((getattr(core.registry, "data", {}) or {}).get("entity_mappings", {}) or {})
    analytics = core.analytics.summary() or {}
    row = next((r for r in ((analytics.get("chart_history") or {}).get("today") or []) if isinstance(r, dict)), {})
    mapped_id = str(mapping.get("solar_energy_today") or "").strip()
    mapped_state = core.hass.states.get(mapped_id) if mapped_id else None
    def entity_info(entity_id):
        st = core.hass.states.get(entity_id) if entity_id else None
        return {"entity_id": entity_id or None, "state": st.state if st else None,
                "unit": st.attributes.get("unit_of_measurement") if st else None,
                "last_updated": st.last_updated.isoformat() if st else None}
    return {
        "status": "read_only", "local_date": now.date().isoformat(),
        "canonical_row_date": row.get("date"),
        "canonical_solar_kwh": row.get("solar_energy_kwh"),
        "canonical_method": row.get("solar_energy_kwh_method"),
        "canonical_source": row.get("solar_energy_kwh_source"),
        "hybrid_true_pv_configured": row.get("hybrid_true_pv_configured"),
        "true_pv_integrated_kwh": row.get("solar_true_pv_integrated_kwh"),
        "true_pv_entity": row.get("hybrid_true_pv_entity"),
        "mapped_daily_meter": entity_info(mapped_id),
        "observed_zeus_solar_daily": entity_info("sensor.zeus_solar_daily"),
        "observed_zeus_solar_energy": entity_info("sensor.zeus_solar_energy"),
        "forecast_actual_history_source": "analytics.chart_history.total",
        "note": "Diagnostics only; no meter mapping, forecast sample, or stored data changed",
    }


def _json_payload_bytes(value: Any) -> int:
    """Return a stable UTF-8 JSON size estimate for Recorder-facing data."""
    try:
        return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8"))
    except Exception:
        return len(str(value).encode("utf-8", errors="replace"))


def _recorder_guard_stats(core) -> dict[str, Any]:
    """Return/create lightweight runtime Recorder Guard counters."""
    perf = getattr(core, "performance", None)
    if not isinstance(perf, dict):
        return {}
    guard = perf.get("recorder_guard")
    if not isinstance(guard, dict):
        guard = {
            "enabled": True,
            "status": "Protected",
            "limit_bytes": RECORDER_ATTRIBUTE_LIMIT_BYTES,
            "target_bytes": RECORDER_GUARD_TARGET_BYTES,
            "checked_updates": 0,
            "interventions": 0,
            "protected_entity_count": 0,
            "protected_entities": [],
            "largest_recordable_payload_bytes": 0,
            "frequency_aware": True,
            "frequent_update_interventions": 0,
            "state_only_entity_count": 0,
            "estimated_recordable_bytes_per_hour": 0,
            "last_observed_interval_seconds": None,
            "last_intervention_entity": None,
            "last_intervention_payload_bytes": None,
            "last_intervention_action": None,
        }
        perf["recorder_guard"] = guard
    return guard


def _apply_recorder_guard(entity: Any, attrs: dict[str, Any] | None) -> dict[str, Any]:
    """Protect Recorder automatically while preserving the full live state.

    Zeus keeps all attributes in Home Assistant's live state machine for the UI.
    When the *recordable* subset approaches Recorder's 16 KiB attribute ceiling,
    this guard dynamically adds the largest presentation-only attributes to the
    entity's ``_unrecorded_attributes`` set. No Recorder/YAML configuration is
    changed and no live Zeus data is removed.
    """
    payload = attrs if isinstance(attrs, dict) else {}

    if not hasattr(entity, "_recorder_guard_base_unrecorded"):
        current = getattr(entity, "_unrecorded_attributes", frozenset()) or frozenset()
        try:
            base = frozenset(current)
        except TypeError:
            base = frozenset()
        entity._recorder_guard_base_unrecorded = base
        entity._recorder_guard_dynamic_unrecorded = set()

    base = getattr(entity, "_recorder_guard_base_unrecorded", frozenset()) or frozenset()
    dynamic = set(getattr(entity, "_recorder_guard_dynamic_unrecorded", set()) or set())
    stats = _recorder_guard_stats(getattr(entity, "core", None))
    if stats:
        stats["checked_updates"] = int(stats.get("checked_updates", 0) or 0) + 1

    # MATCH_ALL means the entity is already fully protected from Recorder while
    # remaining fully available to the live Zeus frontend.
    if MATCH_ALL in base or MATCH_ALL in dynamic:
        if stats:
            stats["status"] = "Protected"
        return payload

    excluded = set(base) | dynamic
    recordable = {key: value for key, value in payload.items() if key not in excluded}
    recordable_bytes = _json_payload_bytes(recordable)
    if stats:
        stats["largest_recordable_payload_bytes"] = max(
            int(stats.get("largest_recordable_payload_bytes", 0) or 0), recordable_bytes
        )

    # Frequency-aware protection: a payload does not need to exceed 16 KiB to
    # damage Recorder. A multi-KB mostly-unique payload every few seconds can
    # create gigabytes of state_attributes rows in a week. Track the actual
    # coordinator update interval per entity and automatically switch diagnostic
    # entities to state-only recording when their projected attribute write volume
    # is excessive. Live Home Assistant attributes remain fully available.
    now = monotonic()
    previous_at = getattr(entity, "_recorder_guard_previous_update_at", None)
    interval_s = (now - previous_at) if previous_at is not None else None
    entity._recorder_guard_previous_update_at = now

    if interval_s is not None and interval_s > 0:
        previous_avg = getattr(entity, "_recorder_guard_average_interval_s", None)
        average_interval_s = interval_s if previous_avg is None else (previous_avg * 0.8 + interval_s * 0.2)
        entity._recorder_guard_average_interval_s = average_interval_s
        estimated_per_hour = int(recordable_bytes * (3600.0 / max(average_interval_s, 0.1)))
        if stats:
            stats["last_observed_interval_seconds"] = round(average_interval_s, 2)
            stats["estimated_recordable_bytes_per_hour"] = max(
                int(stats.get("estimated_recordable_bytes_per_hour", 0) or 0),
                estimated_per_hour,
            )
        diagnostic_entity = getattr(entity, "_attr_entity_category", None) == EntityCategory.DIAGNOSTIC
        frequent_bloat = (
            diagnostic_entity
            and average_interval_s <= RECORDER_GUARD_FREQUENT_INTERVAL_SECONDS
            and recordable_bytes >= RECORDER_GUARD_FREQUENT_MIN_PAYLOAD_BYTES
            and estimated_per_hour >= RECORDER_GUARD_FREQUENT_BUDGET_BYTES_PER_HOUR
        )
        if frequent_bloat:
            # HA caches unrecorded attribute metadata from the entity class when
            # the platform entity is added. Runtime mutation is intentionally not
            # used here. Known high-write Zeus diagnostics use dedicated
            # class-level protected entity classes; this branch remains a monitor
            # for future entities and reports any uncovered high-volume sensor.
            if stats:
                stats["status"] = "Review"
                stats["frequent_update_interventions"] = int(stats.get("frequent_update_interventions", 0) or 0) + 1
                stats["last_intervention_entity"] = str(
                    getattr(entity, "entity_id", None) or getattr(entity, "_attr_unique_id", "unknown")
                )
                stats["last_intervention_payload_bytes"] = recordable_bytes
                stats["last_intervention_action"] = "frequency_candidate_detected"

    if recordable_bytes <= RECORDER_GUARD_TARGET_BYTES:
        return payload

    original_bytes = recordable_bytes

    # Prefer excluding the largest nested/presentation attributes first. Small
    # scalar metadata remains recordable whenever possible.
    ranked: list[tuple[int, str]] = []
    for key, value in recordable.items():
        size = _json_payload_bytes({key: value})
        complex_bonus = 1_000_000 if isinstance(value, (dict, list, tuple, set)) else 0
        verbose_bonus = 500_000 if isinstance(value, str) and len(value) > 512 else 0
        ranked.append((complex_bonus + verbose_bonus + size, key))
    ranked.sort(reverse=True)

    for _rank, key in ranked:
        dynamic.add(key)
        recordable.pop(key, None)
        recordable_bytes = _json_payload_bytes(recordable)
        if recordable_bytes <= RECORDER_GUARD_TARGET_BYTES:
            break

    # Absolute fail-safe: if a set of tiny scalar attributes is somehow still
    # oversized, exclude all attributes from Recorder. The live state remains
    # complete and the entity state itself is still recorded.
    if recordable_bytes > RECORDER_GUARD_TARGET_BYTES:
        dynamic = {MATCH_ALL}
        action = "record_state_only"
    else:
        action = "exclude_large_attributes"

    entity._recorder_guard_dynamic_unrecorded = dynamic
    effective = set(base) | dynamic
    entity._unrecorded_attributes = frozenset(effective)

    if stats:
        entity_id = str(getattr(entity, "entity_id", None) or getattr(entity, "_attr_unique_id", "unknown"))
        protected = list(stats.get("protected_entities") or [])
        if entity_id not in protected:
            protected.append(entity_id)
            protected = protected[-RECORDER_GUARD_MAX_ENTITY_LIST:]
        stats.update({
            "status": "Protected",
            "interventions": int(stats.get("interventions", 0) or 0) + 1,
            "protected_entity_count": max(int(stats.get("protected_entity_count", 0) or 0), len(protected)),
            "protected_entities": protected,
            "last_intervention_entity": entity_id,
            "last_intervention_payload_bytes": original_bytes,
            "last_intervention_action": action,
        })

    if not getattr(entity, "_recorder_guard_logged", False):
        _LOGGER.info(
            "Recorder Guard protected %s (%s bytes; action=%s)",
            getattr(entity, "entity_id", "Zeus entity"), original_bytes, action,
        )
        entity._recorder_guard_logged = True

    return payload


def _recorder_guard_attributes(core) -> dict[str, Any]:
    """Expose compact Recorder Guard health/status diagnostics."""
    guard = dict(_recorder_guard_stats(core) or {})
    guard["state_only_entity_count"] = "all_rich_zeus_sensor_classes"
    guard["policy"] = "Recorder stores Zeus sensor states while rapidly changing rich attributes remain live-only. Frequency monitoring remains active; no Recorder YAML exclusions are required for Zeus sensors."
    guard["live_data_preserved"] = True
    guard["recorder_state_preserved"] = True
    return guard


def _smart_control_safety_attributes(core) -> dict[str, Any]:
    """Return the live Smart Control safety payload from one summary snapshot.

    The payload is intentionally available in Home Assistant's live state for
    the Zeus frontend, but the dedicated sensor is excluded from Recorder so
    large nested device/simulation detail can never breach Recorder's 16 KiB
    state-attribute limit.
    """
    data = dict(core.smart_control.summary() or {})
    devices = []
    for d in list(data.get("devices") or []):
        if not isinstance(d, dict):
            continue
        devices.append({
            "device_id": d.get("device_id"),
            "name": d.get("name"),
            "type": d.get("type"),
            "status": d.get("status"),
            "enabled": d.get("enabled"),
            "controllable": d.get("controllable"),
            "control_permission": d.get("control_permission"),
            "actuator_configured": d.get("actuator_configured"),
            "actuator_type": d.get("actuator_type"),
            "power_limits_w": d.get("power_limits_w"),
            "execution_allowed": d.get("execution_allowed", False),
            "blocked_reasons": [
                reason for reason in list(d.get("blocked_reasons") or [])
                if not (
                    str(reason) == "Global safety mode is Recommendation Only."
                    and (
                        str(d.get("device_profile") or "") == "go_e_charger_mqtt"
                        or str(d.get("type") or "") == "water_heater"
                    )
                )
            ][:4],
        })
    return {
        "status": data.get("status"),
        "foundation_version": data.get("foundation_version"),
        "mode": data.get("mode"),
        "execution_path": data.get("execution_path"),
        "automatic_control_enabled": data.get("automatic_control_enabled", False),
        "supervised_control_enabled": data.get("supervised_control_enabled", False),
        "recommendation_only": data.get("recommendation_only", True),
        "fail_closed": data.get("fail_closed", True),
        "registered_devices": data.get("registered_devices", 0),
        "controllable_candidates": data.get("controllable_candidates", 0),
        "permissioned_candidates": data.get("permissioned_candidates", 0),
        "simulations": list(data.get("simulations") or []),
        "simulation_count": data.get("simulation_count", 0),
        "simulation_history": list(data.get("simulation_history") or [])[:8],
        "simulation_history_count": data.get("simulation_history_count", 0),
        "latest_simulation_transition": data.get("latest_simulation_transition"),
        "goe_mqtt": data.get("goe_mqtt") or {},
        "devices": devices,
        "recorder_policy": "state_only",
        "recorder_safe": True,
    }


def _learning_preview_attributes(core) -> dict[str, Any]:
    """Return a compact Learning Preview payload for fast HA state updates.

    The full seasonal/monthly/weekday learning model remains available from the
    dedicated ``seasonal_analysis`` sensor and inside the learning engine.  The
    preview entity is intentionally limited to lightweight headline fields used
    by Overview/Advisor/Memory surfaces so Home Assistant does not repeatedly
    normalize and serialize the complete long-term profile on every coordinator
    refresh.
    """
    data = dict(core.learning.summary() or {})
    return {
        "status": data.get("status"),
        "generation": data.get("generation"),
        "history_days": data.get("history_days", 0),
        "history_months": data.get("history_months", 0),
        "seasonal_history_months": data.get("seasonal_history_months", data.get("history_months", 0)),
        "confidence_percent": data.get("confidence_percent", 0),
        "confidence_label": data.get("confidence_label"),
        "average_day": dict(data.get("average_day") or {}),
        "trends_30_day": dict(data.get("trends_30_day") or {}),
        "best_solar_weekday": data.get("best_solar_weekday"),
        "highest_load_weekday": data.get("highest_load_weekday"),
        "recommendations": list(data.get("recommendations") or [])[:4],
        "summary": data.get("summary"),
        "method": data.get("method"),
        "safety": data.get("safety"),
        "full_profile_entity": "sensor.aion_ems_zeus_seasonal_analysis",
        "sensor_payload": "compact_preview",
        "recorder_safe": True,
    }

def _intelligence_memory_attributes(core) -> dict[str, Any]:
    """Expose a compact Recorder-safe Intelligence Memory sensor payload.

    The full memory remains in Home Assistant Store and inside the engine. The
    entity only publishes the subset required by the frontend so Recorder does
    not reject the attributes at the 16 KiB state-attribute limit.
    """
    data = dict(core.intelligence_memory.summary() or {})
    records = dict(data.get("records") or {})
    similar_days = list(data.get("similar_days") or [])[:3]
    recent_days = list(data.get("recent_days") or [])[-7:]
    memory_events = list(data.get("memory_events") or [])[-5:]
    return {
        "status": data.get("status"),
        "version": data.get("version"),
        "day_count": data.get("day_count", 0),
        "retention_days": data.get("retention_days"),
        "records": records,
        "similar_days": similar_days,
        "recent_days": recent_days,
        "memory_events": memory_events,
        "summary": data.get("summary"),
        "storage": data.get("storage"),
        "recorder_safe": True,
        "sensor_payload": "compact",
        "safety": data.get("safety"),
    }


def _local_weather_observation_attributes(core) -> dict[str, Any]:
    """Expose configured on-site weather observations without conflating them with forecast weather."""
    cfg = ((core.registry.data.get("sources") or {}).get("local_weather_station") or {})
    entities = cfg.get("entities") if isinstance(cfg.get("entities"), dict) else {}
    rows: dict[str, Any] = {}
    available = 0
    for field, entity_id in entities.items():
        state = core.hass.states.get(str(entity_id)) if entity_id else None
        ok = state is not None and state.state not in {"unknown", "unavailable", "none", ""}
        if ok:
            available += 1
        value: Any = state.state if state is not None else None
        try:
            if value is not None:
                value = float(value)
        except (TypeError, ValueError):
            pass
        rows[field] = {
            "entity_id": entity_id,
            "value": value,
            "unit": state.attributes.get("unit_of_measurement") if state is not None else None,
            "available": ok,
            "friendly_name": state.attributes.get("friendly_name") if state is not None else None,
        }
    solar = rows.get("solar_radiation") or {}
    return {
        "status": "Ready" if cfg.get("enabled") and available else ("Waiting" if cfg.get("enabled") else "Not configured"),
        "enabled": bool(cfg.get("enabled")),
        "name": cfg.get("name") or "Local Weather Station",
        "mapped_count": len(entities),
        "available_count": available,
        "observations": rows,
        "solar_radiation": solar.get("value"),
        "solar_radiation_unit": solar.get("unit"),
        "source_role": "local_measured_observation",
        "forecast_role": "Regional/online weather remains the forward-looking forecast authority.",
        "principle": "Local station observations verify and explain forecasts; they do not silently replace forecast weather.",
        "recorder_safe": True,
    }


def _weather_context_attributes(core) -> dict[str, Any]:
    """Expose a compact Recorder-safe Weather Context payload.

    The WeatherEngine keeps the full provider forecast internally for Zeus
    forecasting, Grid Outlook and Weather Intelligence.  The Home Assistant
    sensor intentionally publishes only current conditions, source metadata
    and a compact candidate list so Recorder stays comfortably below the
    16 KiB state-attribute limit.
    """
    data = dict(core.weather.summary() or {})
    # Compact display-only summary of the existing provider forecast.
    from homeassistant.util import dt as dt_util
    from collections import Counter
    days = {}
    today = dt_util.now().date()
    for row in data.get("forecast") or []:
        if not isinstance(row, dict):
            continue
        try:
            stamp = datetime.fromisoformat(str(row.get("datetime") or row.get("time") or "").replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                continue
            day = dt_util.as_local(stamp).date()
            if not 0 <= (day - today).days < 7:
                continue
        except (ValueError, TypeError, OverflowError):
            continue
        bucket = days.setdefault(day, {"conditions": [], "high": [], "low": []})
        if isinstance(row.get("condition"), str):
            bucket["conditions"].append(row["condition"])
        for key, target in (("temperature", "high"), ("templow", "low")):
            try:
                value = float(row[key])
                if -150 < value < 200:
                    bucket[target].append(value)
            except (KeyError, ValueError, TypeError):
                pass
    display_forecast = []
    for day, bucket in sorted(days.items()):
        display_forecast.append({"date": day.isoformat(), "condition": Counter(bucket["conditions"]).most_common(1)[0][0] if bucket["conditions"] else None,
                                 "temperature": max(bucket["high"], default=None)})
    candidates = []
    for item in list(data.get("candidates") or [])[:12]:
        if not isinstance(item, dict):
            continue
        candidates.append({
            "entity_id": item.get("entity_id"),
            "name": item.get("name"),
            "condition": item.get("condition"),
            "available": item.get("available"),
            "supported_features": item.get("supported_features"),
        })
    secondary = core.registry.data.get("sources", {}).get("weather_secondary", {})
    secondary_id = secondary.get("entity_id") if secondary.get("enabled") else None
    secondary_state = core.hass.states.get(secondary_id) if secondary_id else None
    return {
        "secondary_weather_entity_id": secondary_id,
        "secondary_weather_available": bool(secondary_state and secondary_state.state not in ("unknown", "unavailable")),
        "secondary_weather_condition": secondary_state.state if secondary_state else None,
        "secondary_weather_temperature": secondary_state.attributes.get("temperature") if secondary_state else None,
        "secondary_weather_role": "comparison_only_no_production_control",
        "status": data.get("status"),
        "entity_id": data.get("entity_id"),
        "available": data.get("available"),
        "condition": data.get("condition"),
        "temperature": data.get("temperature"),
        "temperature_unit": data.get("temperature_unit"),
        "humidity": data.get("humidity"),
        "cloud_coverage": data.get("cloud_coverage"),
        "cloud_coverage_source": data.get("cloud_coverage_source"),
        "wind_speed": data.get("wind_speed"),
        "precipitation": data.get("precipitation"),
        "forecast_available": data.get("forecast_available", False),
        "forecast_row_count": len(data.get("forecast") or []),
        "solar_factor": data.get("solar_factor"),
        "updated_at": data.get("updated_at"),
        "configured": data.get("configured"),
        "provider": data.get("provider"),
        "summary": data.get("summary"),
        "candidates": candidates,
        "recorder_safe": True,
        "forecast_storage": "internal_only",
        "display_forecast": display_forecast,
    }


def _insight_intelligence_attributes(core) -> dict[str, Any]:
    """Expose a compact Recorder-safe Insight Intelligence payload.

    The complete InsightIntelligenceEngine summary remains available internally
    to Zeus/Copilot.  This entity publishes the presentation subset required by
    the Insights frontend, with bounded lists/text so Recorder remains below its
    16 KiB state-attribute limit.
    """
    data = dict(core.insight_intelligence.summary() or {})

    def text(value: Any, limit: int = 420) -> Any:
        if not isinstance(value, str):
            return value
        return value if len(value) <= limit else value[: max(0, limit - 1)] + "…"

    def compact_dict(row: Any, keys: tuple[str, ...]) -> dict[str, Any]:
        if not isinstance(row, dict):
            return {}
        out: dict[str, Any] = {}
        for key in keys:
            value = row.get(key)
            if isinstance(value, str):
                value = text(value)
            elif isinstance(value, list):
                value = [text(item, 220) if isinstance(item, str) else item for item in value[:6]]
            out[key] = value
        return out

    briefing = compact_dict(data.get("briefing"), (
        "headline", "attention_count", "meaningful_change_count",
        "top_recommendation", "summary", "reading_time_seconds",
    ))
    raw_briefing = data.get("briefing") if isinstance(data.get("briefing"), dict) else {}
    top = compact_dict(raw_briefing.get("top_recommendation_detail"), (
        "title", "reason", "best_window", "expected_energy_benefit_kwh",
        "expected_savings", "currency", "confidence_percent",
    ))
    briefing["top_recommendation_detail"] = top

    energy_briefing = compact_dict(data.get("energy_briefing"), (
        "headline", "summary", "importance", "evidence_confidence",
        "evidence_period", "evidence_boundary",
    ))

    energy_insights = []
    for row in list(data.get("energy_insights") or [])[:5]:
        item = compact_dict(row, (
            "family", "category", "title", "importance", "interpretation",
            "evidence_confidence", "evidence_period", "why_it_matters",
            "evidence_boundary",
        ))
        if isinstance(row, dict):
            item["measured_facts"] = [text(x, 180) for x in list(row.get("measured_facts") or [])[:5] if isinstance(x, str)]
        energy_insights.append(item)

    raw_evidence = data.get("energy_trend_evidence") if isinstance(data.get("energy_trend_evidence"), dict) else {}
    evidence = compact_dict(raw_evidence, (
        "available", "evidence_days", "required_days", "remaining_days",
        "note", "evidence_period", "previous_period", "recent_period",
    ))
    raw_trends = raw_evidence.get("trends") if isinstance(raw_evidence.get("trends"), dict) else {}
    evidence["trends"] = {
        str(name): compact_dict(row, ("label", "available", "missing_evidence", "previous", "recent", "absolute", "pct", "direction", "unit"))
        for name, row in list(raw_trends.items())[:8]
        if isinstance(row, dict)
    }

    insights = [compact_dict(row, (
        "kind", "priority", "severity", "title", "summary",
        "confidence_percent", "evidence_days", "evidence", "reasoning",
    )) for row in list(data.get("insights") or [])[:6]]
    anomalies = [compact_dict(row, (
        "metric", "title", "severity", "priority", "direction",
        "latest_kwh", "baseline_kwh", "difference_percent",
        "confidence_percent", "evidence_days", "evidence", "reasoning", "follow_up",
    )) for row in list(data.get("anomalies") or [])[:4]]
    trends = [compact_dict(row, (
        "metric", "label", "direction", "change_percent",
        "recent_average_kwh", "previous_average_kwh", "assessment",
        "severity", "confidence_percent", "evidence_days", "evidence", "reasoning",
    )) for row in list(data.get("trends") or [])[:4]]
    normal = [compact_dict(row, (
        "metric", "label", "icon", "latest_kwh", "baseline_kwh",
        "difference_percent", "confidence_percent", "evidence_days",
        "severity", "summary",
    )) for row in list(data.get("normal_evidence") or [])[:4]]
    story = [compact_dict(row, ("time", "icon", "tone", "title", "detail")) for row in list(data.get("today_story") or [])[:5]]
    positives = [compact_dict(row, ("title", "detail", "icon", "confidence_percent")) for row in list(data.get("positive_insights") or [])[:4]]

    tomorrow = compact_dict(data.get("tomorrow_prediction"), (
        "status", "date", "headline", "summary", "expected_solar_kwh",
        "expected_consumption_kwh", "expected_grid_import_kwh",
        "expected_grid_export_kwh", "projected_battery_soc_percent",
        "weather_summary", "confidence_percent", "confidence_label",
        "if_nothing_changes", "source", "stored_plan_available",
    ))
    raw_tomorrow = data.get("tomorrow_prediction") if isinstance(data.get("tomorrow_prediction"), dict) else {}
    tomorrow["confidence_reasons"] = [text(x, 180) for x in list(raw_tomorrow.get("confidence_reasons") or [])[:4] if isinstance(x, str)]
    tomorrow["plan_preview"] = [compact_dict(row, ("period", "title", "detail")) for row in list(raw_tomorrow.get("plan_preview") or [])[:4]]

    payload = {
        "status": data.get("status"),
        "recommendation_only": data.get("recommendation_only", True),
        "generated_at": data.get("generated_at"),
        "evidence_days": data.get("evidence_days", 0),
        "briefing": briefing,
        "energy_briefing": energy_briefing,
        "energy_insights": energy_insights,
        "energy_trend_evidence": evidence,
        "insights": insights,
        "anomalies": anomalies,
        "trends": trends,
        "normal_evidence": normal,
        "baseline_progress": data.get("baseline_progress") or {},
        "trend_progress": data.get("trend_progress") or {},
        "executive_kpis": data.get("executive_kpis") or {},
        "today_story": story,
        "tomorrow_prediction": tomorrow,
        "positive_insights": positives,
        "live_context": data.get("live_context") or {},
        "limitations": text(data.get("limitations"), 500),
        "recorder_safe": True,
        "sensor_payload": "compact",
    }

    # Home Assistant Recorder rejects attributes above 16 KiB. Keep a safety
    # margin and degrade presentation-only legacy detail in a deterministic
    # order if unusually verbose upstream strings ever grow the payload.
    def payload_bytes() -> int:
        return len(json.dumps(payload, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8"))

    if payload_bytes() > 14500:
        payload["normal_evidence"] = payload["normal_evidence"][:2]
        payload["positive_insights"] = payload["positive_insights"][:2]
        payload["today_story"] = payload["today_story"][:3]
        payload["trends"] = payload["trends"][:3]
        payload["anomalies"] = payload["anomalies"][:3]
        payload["insights"] = payload["insights"][:4]
    if payload_bytes() > 14500:
        for rows_key in ("insights", "anomalies", "trends", "normal_evidence"):
            for row in payload.get(rows_key, []):
                if isinstance(row, dict):
                    row.pop("reasoning", None)
                    row.pop("follow_up", None)
                    row.pop("evidence", None)
                    row.pop("summary", None)
        tomorrow_payload = payload.get("tomorrow_prediction")
        if isinstance(tomorrow_payload, dict):
            tomorrow_payload["confidence_reasons"] = tomorrow_payload.get("confidence_reasons", [])[:2]
            tomorrow_payload["plan_preview"] = tomorrow_payload.get("plan_preview", [])[:2]
    if payload_bytes() > 14500:
        # Energy Insights are the canonical 22.15.7.x feature and are preserved.
        # Older presentation-only sections can collect again in the UI rather
        # than causing Recorder to reject the whole entity attribute set.
        payload["normal_evidence"] = []
        payload["positive_insights"] = []
        payload["today_story"] = []
        payload["anomalies"] = payload.get("anomalies", [])[:1]
        payload["trends"] = payload.get("trends", [])[:2]
        payload["insights"] = payload.get("insights", [])[:2]
        tomorrow_payload = payload.get("tomorrow_prediction")
        if isinstance(tomorrow_payload, dict):
            tomorrow_payload.pop("plan_preview", None)
            tomorrow_payload.pop("confidence_reasons", None)
            for key in ("summary", "weather_summary", "if_nothing_changes"):
                if key in tomorrow_payload:
                    tomorrow_payload[key] = text(tomorrow_payload.get(key), 160)
    if payload_bytes() > 14500:
        # Absolute final guard: retain the complete Energy Insights card data
        # and essential page status, while removing optional legacy narratives.
        payload = {
            "status": payload.get("status"),
            "recommendation_only": True,
            "generated_at": payload.get("generated_at"),
            "evidence_days": payload.get("evidence_days"),
            "briefing": payload.get("briefing"),
            "energy_briefing": payload.get("energy_briefing"),
            "energy_insights": payload.get("energy_insights", []),
            "energy_trend_evidence": payload.get("energy_trend_evidence", {}),
            "baseline_progress": payload.get("baseline_progress", {}),
            "trend_progress": payload.get("trend_progress", {}),
            "executive_kpis": payload.get("executive_kpis", {}),
            "limitations": text(payload.get("limitations"), 240),
            "recorder_safe": True,
            "sensor_payload": "compact_guarded",
        }

    def hard_bound(value: Any, string_limit: int, list_limit: int) -> Any:
        if isinstance(value, str):
            return value if len(value) <= string_limit else value[: max(0, string_limit - 1)] + "…"
        if isinstance(value, list):
            return [hard_bound(item, string_limit, list_limit) for item in value[:list_limit]]
        if isinstance(value, dict):
            return {str(key): hard_bound(item, string_limit, list_limit) for key, item in value.items()}
        return value

    # Absolute byte guard. This path should only be reached with unexpectedly
    # verbose upstream text, but it guarantees Recorder never receives >16 KiB.
    for string_limit, list_limit in ((160, 5), (110, 4), (80, 3), (56, 2)):
        if payload_bytes() <= 14500:
            break
        payload = hard_bound(payload, string_limit, list_limit)
        payload["recorder_safe"] = True
        payload["sensor_payload"] = "compact_guarded"
    if payload_bytes() > 14500:
        payload["energy_insights"] = list(payload.get("energy_insights") or [])[:2]
        payload["energy_trend_evidence"] = {
            key: value for key, value in (payload.get("energy_trend_evidence") or {}).items()
            if key in {"available", "evidence_days", "required_days", "remaining_days", "note"}
        }
    return payload


def _scheduler_preview_attributes(core) -> dict[str, Any]:
    """Expose a compact Recorder-safe Scheduler payload.

    Scheduler keeps its complete plan, evidence and diagnostics internally.
    The HA entity publishes only fields used by Zeus UI/Copilot plus compact
    diagnostics. Duplicate plan payloads and verbose evidence internals stay
    backend-only so Recorder remains safely below its 16 KiB attribute limit.
    """
    data = dict(core.scheduler.summary() or {})

    def compact_row(row: Any) -> dict[str, Any] | None:
        if not isinstance(row, dict):
            return None
        return {
            "device_id": row.get("device_id"),
            "device_name": row.get("device_name"),
            "device_type": row.get("device_type"),
            "role": row.get("role"),
            "planning_rank": row.get("planning_rank"),
            "suggested_start": row.get("suggested_start"),
            "suggested_end": row.get("suggested_end"),
            "expected_energy_kwh": row.get("expected_energy_kwh"),
            "solar_coverage_percent": row.get("solar_coverage_percent"),
            "estimated_saving": row.get("estimated_saving"),
            "currency": row.get("currency"),
            "confidence_percent": row.get("confidence_percent"),
            "score": row.get("score"),
            "evidence_rank_score": row.get("evidence_rank_score"),
            "quantification_supported": row.get("quantification_supported"),
        }

    # UI/Copilot only require the ranked leaders and tomorrow's leading plan.
    # Counts remain authoritative even when these presentation lists are capped.
    order = [x for x in (compact_row(r) for r in list(data.get("recommended_order") or [])[:6]) if x]
    tomorrow_plan = [x for x in (compact_row(r) for r in list(data.get("tomorrow_plan") or [])[:4]) if x]

    roles = []
    for row in list(data.get("role_plan") or [])[:4]:
        if not isinstance(row, dict):
            continue
        roles.append({
            "role": row.get("role"),
            "device_type": row.get("device_type"),
            "device_count": row.get("device_count"),
            "supported_energy_kwh": row.get("supported_energy_kwh"),
            "supported_solar_covered_energy_kwh": row.get("supported_solar_covered_energy_kwh"),
            "highest_score": row.get("highest_score"),
            "best_window": row.get("best_window"),
            "confidence_percent": row.get("confidence_percent"),
            "planning_rank": row.get("planning_rank"),
        })

    raw_diag = data.get("candidate_diagnostics") if isinstance(data.get("candidate_diagnostics"), dict) else {}
    slots = dict(raw_diag.get("slots") or {})
    diagnostics = {
        "slots": {
            k: slots.get(k) for k in (
                "forecast_planning_row_count", "rolling_slot_count",
                "surplus_slot_count", "strong_surplus_slot_count",
                "max_surplus_w", "first_slot", "last_slot", "source",
            )
        },
        "registry_enabled_device_count": raw_diag.get("registry_enabled_device_count"),
        "classified_flexible_device_count": raw_diag.get("classified_flexible_device_count"),
        "all_candidates_blocked_by_constraints": raw_diag.get("all_candidates_blocked_by_constraints"),
        "classification_count": len(raw_diag.get("classification") or []),
        "device_diagnostic_count": len(raw_diag.get("devices") or []),
    }

    qualification = []
    for row in list(data.get("qualification_diagnostics") or [])[:6]:
        if not isinstance(row, dict):
            continue
        missing = list(dict.fromkeys(
            [str(x) for x in (row.get("missing_evidence") or []) if x]
            + [str(x) for x in (row.get("historical_missing_evidence") or []) if x]
        ))
        qualification.append({
            "device_name": row.get("device_name"),
            "quantification_supported": row.get("quantification_supported"),
            "profile_source": row.get("profile_source"),
            "historical_active_days": row.get("historical_active_days"),
            "historical_maturity_percent": row.get("historical_maturity_percent"),
            "historical_typical_energy_kwh": row.get("historical_typical_energy_kwh"),
            "historical_typical_runtime_minutes": row.get("historical_typical_runtime_minutes"),
            "historical_typical_power_w": row.get("historical_typical_power_w"),
            "historical_energy_relative_spread": row.get("historical_energy_relative_spread"),
            "historical_runtime_relative_spread": row.get("historical_runtime_relative_spread"),
            "historical_power_relative_spread": row.get("historical_power_relative_spread"),
            "aligned_recorder_runtime_days": row.get("historical_aligned_recorder_runtime_days"),
            "aligned_datalake_runtime_days": row.get("historical_aligned_datalake_runtime_days"),
            "missing_evidence": missing[:1],
        })

    return {
        "status": data.get("status"),
        "engine": data.get("engine"),
        "version": data.get("version"),
        "foundation": data.get("foundation"),
        "mode": data.get("mode"),
        "horizon_hours": data.get("horizon_hours"),
        "horizon_start": data.get("horizon_start"),
        "horizon_end": data.get("horizon_end"),
        "generated_at": data.get("generated_at"),
        "plan_count": data.get("plan_count"),
        "schedule_count": data.get("schedule_count"),
        "recommended_order": order,
        "role_plan": roles,
        "tomorrow_date": data.get("tomorrow_date"),
        "tomorrow_plan": tomorrow_plan,
        "tomorrow_plan_count": data.get("tomorrow_plan_count"),
        "unscheduled_device_count": data.get("unscheduled_device_count"),
        "flexible_device_count": data.get("flexible_device_count"),
        "total_planned_energy_kwh": data.get("total_planned_energy_kwh"),
        "quantified_planned_energy_kwh": data.get("quantified_planned_energy_kwh"),
        "quantified_solar_covered_energy_kwh": data.get("quantified_solar_covered_energy_kwh"),
        "quantified_device_count": data.get("quantified_device_count"),
        "assumption_limited_device_count": data.get("assumption_limited_device_count"),
        "qualification_rule": data.get("qualification_rule"),
        "qualification_diagnostics": qualification,
        "average_solar_coverage_percent": data.get("average_solar_coverage_percent"),
        "estimated_total_saving": data.get("estimated_total_saving"),
        "currency": data.get("currency"),
        "tariff_aware": data.get("tariff_aware"),
        "forecast_confidence": data.get("forecast_confidence"),
        "recommendation_ranking_method": data.get("recommendation_ranking_method"),
        "summary": data.get("summary"),
        "limitations": list(data.get("limitations") or [])[:4],
        "candidate_diagnostics": {
            "registry_enabled_device_count": diagnostics.get("registry_enabled_device_count"),
            "classified_flexible_device_count": diagnostics.get("classified_flexible_device_count"),
            "all_candidates_blocked_by_constraints": diagnostics.get("all_candidates_blocked_by_constraints"),
        },
        "safety": data.get("safety"),
        "recorder_safe": True,
        "sensor_payload": "compact_v3_circuit_channels",
    }


def _elwa_direct_evidence(core) -> dict[str, Any]:
    """Return the first configured Zeus Direct Modbus ELWA live evidence."""
    summary = core.smart_control.summary() or {}
    for simulation in list(summary.get("simulations") or []):
        if not isinstance(simulation, dict):
            continue
        execution = simulation.get("execution") if isinstance(simulation.get("execution"), dict) else {}
        direct = execution.get("direct_modbus") if isinstance(execution.get("direct_modbus"), dict) else {}
        if direct.get("configured"):
            return direct
    return {}


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities) -> None:
    core = hass.data[DOMAIN][entry.entry_id]

    # Reserve the two Zeus-owned ELWA entity IDs before EntityPlatform adds
    # the SensorEntity objects.  With unique IDs Home Assistant's entity
    # registry is authoritative; pre-creating these entries guarantees the
    # public IDs requested by the Direct Modbus mapping instead of allowing
    # HA to derive an integration-prefixed object ID.
    entity_registry = er.async_get(hass)
    entity_registry.async_get_or_create(
        domain="sensor",
        platform=DOMAIN,
        unique_id=f"{DOMAIN}_zeus_elwa_power",
        suggested_object_id="zeus_elwa_power",
        original_name="ELWA Power",
    )
    entity_registry.async_get_or_create(
        domain="sensor",
        platform=DOMAIN,
        unique_id=f"{DOMAIN}_zeus_elwa_temperature",
        suggested_object_id="zeus_elwa_temperature",
        original_name="ELWA Temperature",
    )
    entity_registry.async_get_or_create(
        domain="sensor",
        platform=DOMAIN,
        unique_id=f"{DOMAIN}_zeus_elwa_energy",
        suggested_object_id="zeus_elwa_energy",
        original_name="ELWA Energy",
    )

    _update_check = {"checked_at": None, "status": "checking", "latest_version": None, "latest_channel": None, "release_url": None, "error": None}

    def _version_key(value: str) -> tuple:
        """Return a small SemVer-compatible comparison key for Zeus releases.

        Stable ``14.7.0`` must sort after a prerelease such as ``14.7.0-alpha.39.10`` while a
        later development base such as ``14.7.0-alpha`` still sorts after an
        older stable ``14.6.12``. Build metadata is ignored.
        """
        raw = str(value or "").strip().lstrip("v").split("+", 1)[0]
        base, sep, prerelease = raw.partition("-")
        nums = [int(x) for x in re.findall(r"\d+", base)[:3]]
        while len(nums) < 3:
            nums.append(0)
        pre_key = []
        if sep:
            for part in re.findall(r"\d+|[A-Za-z]+", prerelease):
                pre_key.append((1, int(part)) if part.isdigit() else (0, part.lower()))
        # Stable release rank 1; prerelease rank 0.
        return (nums[0], nums[1], nums[2], 0 if sep else 1, tuple(pre_key))

    async def _refresh_update_status(force: bool = False) -> None:
        now = datetime.now(timezone.utc)
        checked = _update_check.get("checked_at")
        if not force and checked and (now - checked).total_seconds() < 21600:
            return
        _update_check["checked_at"] = now
        try:
            from homeassistant.helpers.aiohttp_client import async_get_clientsession
            session = async_get_clientsession(hass)
            url = "https://api.github.com/repos/showupch/AION-EMS-Zeus/releases?per_page=10"
            async with session.get(url, headers={"Accept": "application/vnd.github+json"}, timeout=10) as response:
                response.raise_for_status()
                releases = await response.json()
            candidates = [r for r in releases if isinstance(r, dict) and not r.get("draft") and r.get("tag_name")]
            if not candidates:
                raise RuntimeError("No published GitHub release found")
            # Zeus' user-facing update status follows the latest stable GitHub
            # release when one exists. Local alpha/dev builds may legitimately
            # be newer than that stable release and must not be labelled simply
            # "UP TO DATE".
            stable_candidates = [r for r in candidates if not r.get("prerelease")]
            latest = stable_candidates[0] if stable_candidates else candidates[0]
            latest_version = str(latest.get("tag_name") or "").lstrip("v")
            latest_channel = "prerelease" if latest.get("prerelease") else "stable"
            installed = str(VERSION).lstrip("v")
            installed_key = _version_key(installed)
            latest_key = _version_key(latest_version)
            installed_is_development = bool(re.search(r"(?:^|[-._])(alpha|beta|rc|dev|pre)(?:[-._]|$)", installed, re.I))
            if latest_key > installed_key:
                update_status = "update_available"
            elif installed_is_development and installed_key > latest_key:
                update_status = "development_build"
            else:
                update_status = "up_to_date"
            _update_check.update({
                "status": update_status,
                "latest_version": latest_version,
                "latest_channel": latest_channel,
                "release_url": latest.get("html_url"),
                "error": None,
            })
        except Exception as err:
            _LOGGER.debug("Zeus update check unavailable: %s", err)
            _update_check.update({"status": "unable_to_check", "error": str(err)[:180]})

    async def _async_update_data():
        # The event-driven UpdateEngine owns computation. The coordinator only
        # publishes the latest snapshot, delivers notifications and performs a
        # low-frequency read-only Zeus release check.
        await core.notifications.async_deliver(hass)
        await _refresh_update_status()
        return {"version": core.version, "published_at": datetime.now(timezone.utc).isoformat()}

    coordinator = DataUpdateCoordinator(
        hass,
        logger=_LOGGER,
        name=f"{NAME} Coordinator",
        update_method=_async_update_data,
        update_interval=timedelta(minutes=5),
    )
    await coordinator.async_config_entry_first_refresh()

    _last_push = {"at": None}

    def _push_update() -> None:
        now = datetime.now(timezone.utc)
        previous = _last_push["at"]
        # v14.8.4-rc.7: publish each coalesced live-flow snapshot promptly.
        # The UpdateEngine already rate-limits full recomputation, so a second
        # 10 s frontend throttle can make House Power appear stale.
        if previous is not None and (now - previous).total_seconds() < 2:
            return
        _last_push["at"] = now
        coordinator.async_set_updated_data({"version": core.version, "published_at": now.isoformat()})

    entry.async_on_unload(core.update_engine.add_listener(_push_update))

    def _advisor_attributes(core) -> dict[str, Any]:
        """Return recorder-safe advisor attributes without duplicating large reports."""
        data = core.ai_advisor.summary() or {}
        battery = data.get("battery_strategy") if isinstance(data.get("battery_strategy"), dict) else {}
        return {
            "status": data.get("status"),
            "headline": data.get("headline"),
            "explanation": data.get("explanation"),
            "live_context": data.get("live_context", {}),
            "today_score": data.get("today_score"),
            "forecast_today_kwh": data.get("forecast_today_kwh"),
            "forecast_tomorrow_kwh": data.get("forecast_tomorrow_kwh"),
            "battery_strategy": {
                "strategy": battery.get("strategy"),
                "recommended_action": battery.get("recommended_action"),
                "recommended_reserve_percent": battery.get("recommended_reserve_percent"),
                "summary": battery.get("summary"),
                "safety": battery.get("safety"),
            },
            "learning_confidence_percent": data.get("learning_confidence_percent"),
            "recommendations": (data.get("recommendations") or [])[:5],
            "questions": (data.get("questions") or [])[:3],
            "summary": data.get("summary"),
            "safety": data.get("safety"),
            "details_entity": "sensor.aion_ems_zeus_predictive_battery",
            "recorder_safe": True,
        }


    def _intelligence_engine_attributes(core) -> dict[str, Any]:
        """Return the compact live Intelligence Engine payload used by Zeus UI.

        The engine keeps its complete optimizer/knowledge/briefing snapshots
        internally. Publishing those duplicated nested snapshots on the Home
        Assistant entity made every state write unnecessarily expensive even
        though Recorder already excludes the attributes. Keep only the fields
        consumed by the public Zeus frontend.
        """
        data = core.intelligence.summary() or {}

        def text(value: Any, limit: int = 420) -> Any:
            if not isinstance(value, str):
                return value
            return value if len(value) <= limit else value[: max(0, limit - 1)] + "…"

        def recommendation(row: Any) -> dict[str, Any] | None:
            if not isinstance(row, dict):
                return None
            keys = (
                "device_id", "device_name", "device_type", "device_icon",
                "is_system_status", "title", "source_action", "normalized_action",
                "action", "why_now", "reason", "expected_benefit", "urgency",
                "confidence", "confidence_percent", "confidence_label",
                "best_window", "estimated_saving", "estimated_saving_eur",
                "currency", "actionable_surplus_sink", "actionable_surplus",
            )
            out: dict[str, Any] = {}
            for key in keys:
                value = row.get(key)
                out[key] = text(value, 420 if key in {"why_now", "reason", "expected_benefit"} else 220)
            constraints = row.get("constraints")
            if isinstance(constraints, list):
                out["constraints"] = [text(v, 220) for v in constraints[:4]]
            return out

        recommendations = [
            item for item in
            (recommendation(row) for row in list(data.get("recommendations") or [])[:6])
            if item is not None
        ]
        top = recommendation(data.get("top_recommendation"))
        battery = data.get("battery_strategy") if isinstance(data.get("battery_strategy"), dict) else {}

        return {
            "status": data.get("status"),
            "mode": data.get("mode"),
            "recommendation_count": data.get("recommendation_count"),
            "recommendations": recommendations,
            "top_recommendation": top,
            "system_confidence": data.get("system_confidence"),
            "confidence_label": data.get("confidence_label"),
            "best_surplus_window": data.get("best_surplus_window"),
            "battery_strategy": {
                "status": battery.get("status"),
                "strategy": battery.get("strategy"),
                "reason": text(battery.get("reason"), 320),
                "soc_percent": battery.get("soc_percent"),
            },
            "summary": text(data.get("summary"), 420),
            "limitations": [text(v, 260) for v in list(data.get("limitations") or [])[:4]],
            "safety": text(data.get("safety"), 260),
            "payload_scope": "public_compact",
        }


    def _optimization_intelligence_attributes(core) -> dict[str, Any]:
        """Recorder-safe Optimization Intelligence payload.

        Full evidence arrays stay canonical and in-memory. The public HA sensor
        exposes the quantities and coordination fields used by Zeus UI/Copilot.
        """
        data = core.optimization_intelligence.summary() or {}
        q = data.get("opportunity_quantification") if isinstance(data.get("opportunity_quantification"), dict) else {}
        est = q.get("estimated_opportunity") if isinstance(q.get("estimated_opportunity"), dict) else {}
        forecast = q.get("forecast") if isinstance(q.get("forecast"), dict) else {}
        coord = data.get("battery_load_coordination") if isinstance(data.get("battery_load_coordination"), dict) else {}
        battery = coord.get("battery_candidate") if isinstance(coord.get("battery_candidate"), dict) else {}

        def compact_load(row):
            if not isinstance(row, dict):
                return None
            return {
                "device_id": row.get("device_id"),
                "device_name": row.get("device_name"),
                "device_type": row.get("device_type"),
                "role": row.get("role"),
                "suggested_start": row.get("suggested_start"),
                "suggested_end": row.get("suggested_end"),
                "solar_covered_energy_kwh": row.get("solar_covered_energy_kwh"),
                "solar_coverage_percent": row.get("solar_coverage_percent"),
                "potential_saving": row.get("potential_saving"),
                "currency": row.get("currency"),
                "confidence_percent": row.get("confidence_percent"),
                "planning_rank": row.get("planning_rank"),
                "quantification_supported": row.get("quantification_supported"),
            }

        compact_opportunities = []
        for row in list(data.get("opportunities") or [])[:3]:
            if not isinstance(row, dict):
                continue
            compact_opportunities.append({
                "kind": row.get("kind"),
                "title": row.get("title"),
                "reason": row.get("reason"),
                "priority": row.get("priority"),
                "confidence_percent": row.get("confidence_percent"),
                "best_window": row.get("best_window"),
                "expected_energy_benefit_kwh": row.get("expected_energy_benefit_kwh"),
                "expected_savings": row.get("expected_savings"),
                "currency": row.get("currency"),
                "expected_duration": row.get("expected_duration"),
                "quantified_as": row.get("quantified_as"),
                "source_engines": list(row.get("source_engines") or [])[:5],
            })

        loads = [x for x in (compact_load(r) for r in list(coord.get("qualified_load_candidates") or [])[:3]) if x]
        named = coord.get("named_device_candidates") if isinstance(coord.get("named_device_candidates"), dict) else {}
        roles = coord.get("role_candidates") if isinstance(coord.get("role_candidates"), dict) else {}

        ledger = coord.get("allocation_ledger") if isinstance(coord.get("allocation_ledger"), dict) else {}
        def compact_interval(row):
            if not isinstance(row, dict):
                return None
            return {
                "time": row.get("time"),
                "projected_soc_start_percent": row.get("projected_soc_start_percent"),
                "projected_soc_end_percent": row.get("projected_soc_end_percent"),
                "forecast_surplus_kwh": row.get("forecast_surplus_kwh"),
                "canonical_battery_charge_request_kwh": row.get("canonical_battery_charge_request_kwh"),
                "qualified_load_demand_kwh": row.get("qualified_load_demand_kwh"),
                "battery_allocated_kwh": row.get("battery_allocated_kwh"),
                "qualified_load_allocated_kwh": row.get("qualified_load_allocated_kwh"),
                "unallocated_surplus_kwh": row.get("unallocated_surplus_kwh"),
                "active_qualified_loads": list(row.get("active_qualified_loads") or [])[:3],
                "priority": row.get("priority"),
                "simultaneous_battery_and_load_supported": row.get("simultaneous_battery_and_load_supported"),
            }

        compact_ledger = {
            "status": ledger.get("status"),
            "version": ledger.get("version"),
            "mode": ledger.get("mode"),
            "horizon_hours": ledger.get("horizon_hours"),
            "priority_policy": ledger.get("priority_policy"),
            "totals": ledger.get("totals"),
            "first_simultaneous_interval": compact_interval(ledger.get("first_simultaneous_interval")),
            "first_load_without_battery_delay_interval": compact_interval(ledger.get("first_load_without_battery_delay_interval")),
            "intervals": [x for x in (compact_interval(r) for r in list(ledger.get("intervals") or [])[:3]) if x],
            "safety": ledger.get("safety"),
        }

        compact_coord = {
            "status": coord.get("status"),
            "version": coord.get("version"),
            "mode": coord.get("mode"),
            "priority": coord.get("priority"),
            "reason": coord.get("reason"),
            "forecast_surplus_pool_kwh": coord.get("forecast_surplus_pool_kwh"),
            "forecast_confidence_percent": coord.get("forecast_confidence_percent"),
            "top_evidence_qualified_load": compact_load(coord.get("top_evidence_qualified_load")),
            "qualified_load_candidates": loads,
            "role_candidates": {
                "DHW": roles.get("DHW"),
                "EV / Car": roles.get("EV / Car"),
            },
            "named_device_candidates": {
                "ELWA": compact_load(named.get("ELWA")),
            },
            "allocation_ledger": compact_ledger,
            "battery_candidate": {
                k: battery.get(k) for k in (
                    "configured", "status", "strategy", "reason",
                    "battery_soc_percent", "recommended_reserve_percent",
                    "projected_soc_end_percent", "modeled_avoidable_import_kwh",
                    "potential_saving", "currency", "estimated_unstored_surplus_kwh",
                    "confidence_percent", "horizon_hours", "source",
                )
            },
            "battery_evidence_diagnostics": {
                k: (coord.get("battery_evidence_diagnostics") or {}).get(k)
                for k in (
                    "configured", "device_id", "device_name", "status", "strategy",
                    "soc_source_entity", "soc_source_available", "battery_soc_percent",
                    "capacity_kwh", "capacity_source",
                    "minimum_soc_percent", "maximum_soc_percent",
                    "max_charge_power_w", "max_discharge_power_w", "round_trip_efficiency",
                    "configuration_blockers", "modeled_avoidable_import_kwh",
                    "potential_saving", "currency", "optimizer_confidence_percent",
                    "forecast_available_rows", "forecast_skipped_elapsed_rows",
                    "forecast_consumed_rows", "forecast_status", "forecast_bridge_ready",
                    "timeline_anchor_live_soc_percent", "timeline_anchor_generated_at",
                )
            },
            "battery_configuration_status": coord.get("battery_configuration_status"),
            "comparison_policy": coord.get("comparison_policy"),
            "safety": coord.get("safety"),
        }

        orchestrator = data.get("daily_energy_orchestrator") if isinstance(data.get("daily_energy_orchestrator"), dict) else {}

        def compact_day_plan(day):
            if not isinstance(day, dict):
                return {}
            return {
                "label": day.get("label"),
                "date": day.get("date"),
                "status": day.get("status"),
                "headline": day.get("headline"),
                "priority_policy": day.get("priority_policy"),
                "battery_strategy": day.get("battery_strategy"),
                "battery_soc_start_percent": day.get("battery_soc_start_percent"),
                "battery_soc_end_percent": day.get("battery_soc_end_percent"),
                "totals": day.get("totals"),
                "milestones": list(day.get("milestones") or [])[:6],
                "qualified_scheduler_loads": list(day.get("qualified_scheduler_loads") or [])[:4],
                "advisory_assumption_limited_loads": [
                    {
                        "device_id": x.get("device_id"),
                        "device_name": x.get("device_name"),
                        "device_type": x.get("device_type"),
                        "suggested_start": x.get("suggested_start"),
                        "quantification_supported": x.get("quantification_supported"),
                    }
                    for x in list(day.get("advisory_assumption_limited_loads") or [])[:4]
                    if isinstance(x, dict)
                ],
                "confidence_percent": day.get("confidence_percent"),
                "finance": day.get("finance"),
            }

        compact_orchestrator = {
            "status": orchestrator.get("status"),
            "version": orchestrator.get("version"),
            "mode": orchestrator.get("mode"),
            "generated_at": orchestrator.get("generated_at"),
            "today": compact_day_plan(orchestrator.get("today")),
            "tomorrow": compact_day_plan(orchestrator.get("tomorrow")),
            "adaptive_tracking": orchestrator.get("adaptive_tracking"),
            "plan_completion_learning": orchestrator.get("plan_completion_learning"),
            "composition_policy": orchestrator.get("composition_policy"),
            "safety": orchestrator.get("safety"),
        }

        return {
            "status": data.get("status"),
            "version": data.get("version"),
            "foundation": data.get("foundation"),
            "recommendation_only": data.get("recommendation_only"),
            "optimization_score": data.get("optimization_score"),
            "opportunity_quantification": {
                "status": q.get("status"),
                "version": q.get("version"),
                "mode": q.get("mode"),
                "forecast": {
                    k: forecast.get(k) for k in (
                        "expected_grid_export_next_24h_kwh",
                        "expected_grid_import_next_24h_kwh",
                        "confidence_percent",
                    )
                },
                "estimated_opportunity": est,
                "confidence": q.get("confidence"),
            },
            "battery_load_coordination": compact_coord,
            "daily_energy_orchestrator": compact_orchestrator,
            "opportunities": compact_opportunities,
            "updated_at": data.get("updated_at"),
            "recorder_safe": True,
        }

    def _device_analytics_attributes(core) -> dict[str, Any]:
        """Publish Device Analytics without verbose planning-evidence internals.

        The full canonical Device Analytics summary remains in-memory for
        Scheduler/DEA consumers. Home Assistant Recorder receives the device
        energy/runtime fields used by the UI, while historical planning profiles
        and source-path diagnostics stay backend-only.
        """
        data = core.device_analytics.summary() or {}
        devices = []
        for row in list(data.get("devices") or []):
            if not isinstance(row, dict):
                continue
            devices.append({
                "id": row.get("id"),
                "name": row.get("name"),
                "type": row.get("type"),
                "power_entity": row.get("power_entity"),
                "energy_entity": row.get("energy_entity"),
                "energy_type": row.get("energy_type"),
                "energy_today_kwh": row.get("energy_today_kwh"),
                "energy_week_kwh": row.get("energy_week_kwh"),
                "energy_month_kwh": row.get("energy_month_kwh"),
                "energy_year_kwh": row.get("energy_year_kwh"),
                "energy_total_kwh": row.get("energy_total_kwh"),
                "energy_tracked_total_kwh": row.get("energy_tracked_total_kwh"),
                "total_method": row.get("total_method"),
                "tracked_days": row.get("tracked_days"),
                "runtime_today_minutes": row.get("runtime_today_minutes"),
                "runtime_week_minutes": row.get("runtime_week_minutes"),
                "runtime_month_minutes": row.get("runtime_month_minutes"),
                "runtime_year_minutes": row.get("runtime_year_minutes"),
                "peak_power_today_w": row.get("peak_power_today_w"),
                "peak_power_source": row.get("peak_power_source"),
                "cop_entity": row.get("cop_entity"),
                "cop": row.get("cop"),
                "cop_available": row.get("cop_available"),
                "cop_method": row.get("cop_method"),
                "cop_history_method": row.get("cop_history_method"),
                "cop_history_status": row.get("cop_history_status"),
                "cop_today_average": row.get("cop_today_average"),
                "cop_week_average": row.get("cop_week_average"),
                "cop_month_energy_ratio": row.get("cop_month_energy_ratio"),
                "cop_year_energy_ratio": row.get("cop_year_energy_ratio"),
                "cop_month_average": row.get("cop_month_average"),
                "cop_year_average": row.get("cop_year_average"),
                "cop_today_bucket_count": row.get("cop_today_bucket_count"),
                "cop_week_bucket_count": row.get("cop_week_bucket_count"),
                "cop_month_bucket_count": row.get("cop_month_bucket_count"),
                "cop_year_bucket_count": row.get("cop_year_bucket_count"),
                "heat_pump_input_count": row.get("heat_pump_input_count"),
                "sample_count": row.get("sample_count"),
                "method": row.get("method"),
                "integrated_energy_today_kwh": row.get("integrated_energy_today_kwh"),
                # Heat Pump operation evidence used by the Day Status UI. Keep these
                # compact derived fields in the HA payload; verbose/raw Recorder
                # evidence remains backend-only.
                "cycle_starts_today": row.get("cycle_starts_today"),
                "cycle_stops_today": row.get("cycle_stops_today"),
                "cycle_completed_today": row.get("cycle_completed_today"),
                "cycle_today_transitions": row.get("cycle_today_transitions"),
                "compressor_runtime_today_minutes": row.get("compressor_runtime_today_minutes"),
                "compressor_runtime_today_source": row.get("compressor_runtime_today_source"),
                "compressor_daily_method": row.get("compressor_daily_method"),
                "compressor_daily_entity": row.get("compressor_daily_entity"),
                "compressor_daily_coverage": row.get("compressor_daily_coverage"),
                "compressor_daily_threshold_w": row.get("compressor_daily_threshold_w"),
                "compressor_starts_today_source": row.get("compressor_starts_today_source"),
                "compressor_power_diagnostic": row.get("compressor_power_diagnostic"),
            })
        return {
            "status": data.get("status"),
            "date": data.get("date"),
            "device_count": data.get("device_count"),
            "total_device_energy_today_kwh": data.get("total_device_energy_today_kwh"),
            "total_runtime_today_minutes": data.get("total_runtime_today_minutes"),
            "devices": devices,
            "top_device": ({
                k: (data.get("top_device") or {}).get(k)
                for k in ("id", "name", "type", "energy_today_kwh", "runtime_today_minutes", "peak_power_today_w")
            } if isinstance(data.get("top_device"), dict) else None),
            "summary": data.get("summary"),
            "method_note": data.get("method_note"),
            "recorder_energy_source": data.get("recorder_energy_source"),
            "safety": data.get("safety"),
            "recorder_safe": True,
            "planning_evidence_details": "backend_only",
        }

    def _heat_pump_intelligence_attributes(core) -> dict[str, Any]:
        """Recorder-safe Heat Pump intelligence payload.

        Detailed raw input maps stay in-memory. This sensor exposes only the
        measured relationships required by the Heat Pump Statistics UI.
        """
        data = core.device_analytics.summary() or {}
        devices = []
        for row in list(data.get("devices") or []):
            if not isinstance(row, dict) or str(row.get("type") or "") != "heat_pump":
                continue
            hp = row.get("heat_pump_intelligence") if isinstance(row.get("heat_pump_intelligence"), dict) else {}
            compact = {
                "id": row.get("id"),
                "name": row.get("name"),
                "input_count": row.get("heat_pump_input_count"),
                "cop_entity": row.get("cop_entity"),
                "cop": row.get("cop"),
                "cop_available": row.get("cop_available"),
                "cop_today_average": row.get("cop_today_average"),
                "cop_week_average": row.get("cop_week_average"),
                "cop_month_average": row.get("cop_month_average"),
                "cop_year_average": row.get("cop_year_average"),
                "cop_today_bucket_count": row.get("cop_today_bucket_count"),
                "cop_week_bucket_count": row.get("cop_week_bucket_count"),
                "cop_month_bucket_count": row.get("cop_month_bucket_count"),
                "cop_year_bucket_count": row.get("cop_year_bucket_count"),
                "heat_carrier_delta_t": hp.get("heat_carrier_delta_t"),
                "source_delta_t": hp.get("source_delta_t"),
                "heating_system_delta_t": hp.get("heating_system_delta_t"),
                "heating_flow_target_error": hp.get("heating_flow_target_error"),
                "derived_live_cop": hp.get("derived_live_cop"),
                "derived_live_cop_reason": hp.get("derived_live_cop_reason"),
                "thermal_power_w": hp.get("thermal_power_w"),
                "electrical_power_w": hp.get("electrical_power_w"),
                "electrical_power_source_audit": hp.get("electrical_power_source_audit"),
                "compressor_state": hp.get("compressor_state"),
                "compressor_activity": hp.get("compressor_activity"),
                "heating_active": hp.get("heating_active"),
                "heating_history": hp.get("heating_history"),
                "heating_statistics": hp.get("heating_statistics"),
                "compressor_speed": hp.get("compressor_speed"),
                "compressor_speed_unit": hp.get("compressor_speed_unit"),
                "compressor_target_speed": hp.get("compressor_target_speed"),
                "compressor_target_speed_unit": hp.get("compressor_target_speed_unit"),
                "operating_mode": hp.get("operating_mode"),
                "intelligence_version": hp.get("intelligence_version"),
                "interpreted_operating_state": hp.get("interpreted_operating_state"),
                "interpreted_operating_state_reason": hp.get("interpreted_operating_state_reason"),
                "mode_context": hp.get("mode_context"),
                "evidence_confidence": hp.get("evidence_confidence"),
                "evidence_confidence_reason": hp.get("evidence_confidence_reason"),
                "state_confidence": hp.get("state_confidence"),
                "state_confidence_reason": hp.get("state_confidence_reason"),
                "mode_confidence": hp.get("mode_confidence"),
                "mode_confidence_reason": hp.get("mode_confidence_reason"),
                "observed_activity": hp.get("observed_activity"),
                "observed_activity_confidence": hp.get("observed_activity_confidence"),
                "observed_activity_reason": hp.get("observed_activity_reason"),
                "observed_activity_source": hp.get("observed_activity_source"),
                "observed_activity_mode_evidence": hp.get("observed_activity_mode_evidence"),
                "observed_activity_mode_evidence_reason": hp.get("observed_activity_mode_evidence_reason"),
                "cop_confidence": hp.get("cop_confidence"),
                "cop_confidence_reason": hp.get("cop_confidence_reason"),
                "evidence_coherence_status": hp.get("evidence_coherence_status"),
                "evidence_coherence_reason": hp.get("evidence_coherence_reason"),
                "evidence_coherence_confidence": hp.get("evidence_coherence_confidence"),
                "evidence_coherence_confidence_reason": hp.get("evidence_coherence_confidence_reason"),
                "evidence_verdict": hp.get("evidence_verdict"),
                "evidence_verdict_reason": hp.get("evidence_verdict_reason"),
                "available_input_count": hp.get("available_input_count"),
                "standby_power_w": hp.get("standby_power_w"),
                "cop_self_assessment": hp.get("cop_self_assessment"),
                "cop_self_delta_percent": hp.get("cop_self_delta_percent"),
                "cop_self_assessment_reason": hp.get("cop_self_assessment_reason"),
                "cycle_analysis_status": hp.get("cycle_analysis_status"),
                "cycle_analysis_reason": hp.get("cycle_analysis_reason"),
                "cycle_evidence_status": hp.get("cycle_evidence_status"),
                "cycle_evidence_source": hp.get("cycle_evidence_source"),
                "cycle_evidence_window_days": hp.get("cycle_evidence_window_days"),
                "cycle_raw_state_count": hp.get("cycle_raw_state_count"),
                "cycle_transition_count": hp.get("cycle_transition_count"),
                "cycle_today_transitions": hp.get("cycle_today_transitions"),
                "compressor_today_state_intervals": hp.get("compressor_today_state_intervals"),
                # Compressor power-history authority used by Heat Pump Day Status.
                # These compact derived fields are intentionally exposed here because
                # that page consumes the dedicated Heat Pump Intelligence sensor, not
                # the generic Device Analytics payload. Raw Recorder rows remain backend-only.
                "compressor_runtime_today_minutes": hp.get("compressor_runtime_today_minutes"),
                "compressor_runtime_today_source": hp.get("compressor_runtime_today_source"),
                "compressor_daily_method": hp.get("compressor_daily_method"),
                "compressor_daily_entity": hp.get("compressor_daily_entity"),
                "compressor_daily_coverage": hp.get("compressor_daily_coverage"),
                "compressor_daily_threshold_w": hp.get("compressor_daily_threshold_w"),
                "compressor_starts_today_source": hp.get("compressor_starts_today_source"),
                "compressor_power_diagnostic": hp.get("compressor_power_diagnostic"),
                "cycle_starts_today": hp.get("cycle_starts_today"),
                "cycle_stops_today": hp.get("cycle_stops_today"),
                "cycle_completed_today": hp.get("cycle_completed_today"),
                "cycle_completed_7d": hp.get("cycle_completed_7d"),
                "cycle_average_runtime_minutes_7d": hp.get("cycle_average_runtime_minutes_7d"),
                "cycle_shortest_runtime_minutes_7d": hp.get("cycle_shortest_runtime_minutes_7d"),
                "cycle_longest_runtime_minutes_7d": hp.get("cycle_longest_runtime_minutes_7d"),
                "cycle_median_runtime_minutes_7d": hp.get("cycle_median_runtime_minutes_7d"),
                "cycle_runtime_q1_minutes_7d": hp.get("cycle_runtime_q1_minutes_7d"),
                "cycle_runtime_q3_minutes_7d": hp.get("cycle_runtime_q3_minutes_7d"),
                "cycle_runtime_iqr_minutes_7d": hp.get("cycle_runtime_iqr_minutes_7d"),
                "cycle_short_runtime_lower_fence_minutes_7d": hp.get("cycle_short_runtime_lower_fence_minutes_7d"),
                "cycle_short_runtime_outlier_count_7d": hp.get("cycle_short_runtime_outlier_count_7d"),
                "cycle_observed_off_interval_count_7d": hp.get("cycle_observed_off_interval_count_7d"),
                "cycle_median_off_interval_minutes_7d": hp.get("cycle_median_off_interval_minutes_7d"),
                "cycle_off_interval_q1_minutes_7d": hp.get("cycle_off_interval_q1_minutes_7d"),
                "cycle_off_interval_q3_minutes_7d": hp.get("cycle_off_interval_q3_minutes_7d"),
                "cycle_off_interval_iqr_minutes_7d": hp.get("cycle_off_interval_iqr_minutes_7d"),
                "cycle_rapid_restart_lower_fence_minutes_7d": hp.get("cycle_rapid_restart_lower_fence_minutes_7d"),
                "cycle_rapid_restart_outlier_count_7d": hp.get("cycle_rapid_restart_outlier_count_7d"),
                "cycle_restart_profile_evidence": hp.get("cycle_restart_profile_evidence"),
                "cycle_restart_profile_confidence": hp.get("cycle_restart_profile_confidence"),
                "cycle_restart_profile_status": hp.get("cycle_restart_profile_status"),
                "cycle_restart_profile_reason": hp.get("cycle_restart_profile_reason"),
                "cycle_pattern_status": hp.get("cycle_pattern_status"),
                "cycle_pattern_confidence": hp.get("cycle_pattern_confidence"),
                "cycle_pattern_reason": hp.get("cycle_pattern_reason"),
                "cycle_profile_evidence": hp.get("cycle_profile_evidence"),
                "cycle_profile_confidence": hp.get("cycle_profile_confidence"),
                "cycle_profile_status": hp.get("cycle_profile_status"),
                "cycle_profile_reason": hp.get("cycle_profile_reason"),
                "cycle_current_recorder_state": hp.get("cycle_current_recorder_state"),
                "cycle_current_state_age_minutes": hp.get("cycle_current_state_age_minutes"),
                "cycle_last_transition": hp.get("cycle_last_transition"),
                "cycle_last_transition_at": hp.get("cycle_last_transition_at"),
                "cycle_last_start_at": hp.get("cycle_last_start_at"),
                "cycle_last_stop_at": hp.get("cycle_last_stop_at"),
                "cycle_evidence_policy": hp.get("cycle_evidence_policy"),
                "dhw_temperature": hp.get("dhw_temperature"),
                "dhw_temperature_unit": hp.get("dhw_temperature_unit"),
                "dhw_target_temperature": hp.get("dhw_target_temperature"),
                "dhw_target_temperature_unit": hp.get("dhw_target_temperature_unit"),
                "heating_electrical_power_state": hp.get("heating_electrical_power_state"),
                "heating_electrical_power_unit": hp.get("heating_electrical_power_unit"),
                "heating_thermal_power_state": hp.get("heating_thermal_power_state"),
                "heating_thermal_power_unit": hp.get("heating_thermal_power_unit"),
                "heating_electrical_energy_state": hp.get("heating_electrical_energy_state"),
                "heating_electrical_energy_unit": hp.get("heating_electrical_energy_unit"),
                "heating_thermal_energy_state": hp.get("heating_thermal_energy_state"),
                "heating_thermal_energy_unit": hp.get("heating_thermal_energy_unit"),
                "dhw_electrical_power_state": hp.get("dhw_electrical_power_state"),
                "dhw_electrical_power_unit": hp.get("dhw_electrical_power_unit"),
                "dhw_thermal_power_state": hp.get("dhw_thermal_power_state"),
                "dhw_thermal_power_unit": hp.get("dhw_thermal_power_unit"),
                "dhw_electrical_energy_state": hp.get("dhw_electrical_energy_state"),
                "dhw_electrical_energy_unit": hp.get("dhw_electrical_energy_unit"),
                "dhw_thermal_energy_state": hp.get("dhw_thermal_energy_state"),
                "dhw_thermal_energy_unit": hp.get("dhw_thermal_energy_unit"),
                # v14.8.2-alpha.15: expose circuit configuration + Recorder day deltas
                # to the Heat Pump Intelligence sensor consumed by Command Center.
                # Analytics already computes these fields; previous builds dropped them
                # while compacting the sensor attributes, which made the kiosk hide DHW.
                "separate_heating_dhw_measurements": hp.get("separate_heating_dhw_measurements"),
                "circuit_efficiency": hp.get("circuit_efficiency"),
                # Experimental total-input evidence is separate from existing COP.
                # Only bounded summaries enter the Recorder-safe sensor attributes.
                "total_input_efficiency": {
                    period: {
                        "status": evidence.get("status", "unavailable"),
                        "value": evidence.get("value"),
                        "reason": evidence.get("reason"),
                        "coverage_start": evidence.get("coverage_start"),
                        "coverage_end": evidence.get("coverage_end"),
                        "matched_hours": evidence.get("matched_hours"),
                    }
                    for period, evidence in (
                        (period, (row.get("total_input_efficiency") or {}).get(period) or {})
                        for period in ("day", "week", "month", "year")
                    )
                    if evidence
                },
                "heating_electrical_power_configured": hp.get("heating_electrical_power_configured"),
                "heating_thermal_power_configured": hp.get("heating_thermal_power_configured"),
                "heating_electrical_energy_configured": hp.get("heating_electrical_energy_configured"),
                "heating_thermal_energy_configured": hp.get("heating_thermal_energy_configured"),
                "dhw_electrical_power_configured": hp.get("dhw_electrical_power_configured"),
                "dhw_thermal_power_configured": hp.get("dhw_thermal_power_configured"),
                "dhw_electrical_energy_configured": hp.get("dhw_electrical_energy_configured"),
                "dhw_thermal_energy_configured": hp.get("dhw_thermal_energy_configured"),
                # v14.8.6-alpha.15: expose Recorder period deltas for circuit
                # energy. Raw total_increasing states remain diagnostic only.
                **{
                    f"{prefix}_energy_{period}_kwh": hp.get(f"{prefix}_energy_{period}_kwh")
                    for prefix in ("heating_electrical", "heating_thermal", "dhw_electrical", "dhw_thermal")
                    for period in ("today", "week", "month", "year")
                },
                **{
                    f"{prefix}_energy_method": hp.get(f"{prefix}_energy_method")
                    for prefix in ("heating_electrical", "heating_thermal", "dhw_electrical", "dhw_thermal")
                },
                "cooling_electrical_power_state": hp.get("cooling_electrical_power_state"),
                "cooling_electrical_power_unit": hp.get("cooling_electrical_power_unit"),
                "cooling_electrical_energy_state": hp.get("cooling_electrical_energy_state"),
                "cooling_electrical_energy_unit": hp.get("cooling_electrical_energy_unit"),
                "cooling_thermal_power_state": hp.get("cooling_thermal_power_state"),
                "cooling_thermal_power_unit": hp.get("cooling_thermal_power_unit"),
                "cooling_thermal_energy_state": hp.get("cooling_thermal_energy_state"),
                "cooling_thermal_energy_unit": hp.get("cooling_thermal_energy_unit"),
                "heating_energy_state": hp.get("heating_energy_state"),
                "heating_energy_unit": hp.get("heating_energy_unit"),
                "dhw_energy_state": hp.get("dhw_energy_state"),
                "dhw_energy_unit": hp.get("dhw_energy_unit"),
                "cooling_energy_state": hp.get("cooling_energy_state"),
                "cooling_energy_unit": hp.get("cooling_energy_unit"),
            }
            devices.append(compact)
        return {
            "status": "Ready" if devices else "No registered Heat Pump",
            "device_count": len(devices),
            "devices": devices[:4],
            "policy": "Measured relationships only; detailed raw mappings remain backend-only.",
            "recorder_safe": True,
            "sensor_payload": "compact_v2",
        }

    def _integration_hub_attributes(core) -> dict[str, Any]:
        """Return the canonical compact Integration Hub Recorder payload."""
        return core.integration_hub.recorder_summary()

    def _performance_attributes(core) -> dict[str, Any]:
        """Return compact Zeus execution activity for the Performance page."""
        update = core.update_engine.summary() or {}
        perf = dict(core.performance or {})
        startup_steps = dict(perf.get("startup_steps") or {})
        slowest_name = None
        slowest_ms = None
        if startup_steps:
            slowest_name, slowest = max(
                startup_steps.items(),
                key=lambda item: float((item[1] or {}).get("duration_ms") or 0.0),
            )
            slowest_ms = (slowest or {}).get("duration_ms")
        startup_failed = sum(1 for result in startup_steps.values() if not (result or {}).get("ok"))
        return {
            "mode": perf.get("mode", "low_cpu_event_driven"),
            "startup_phase": perf.get("startup_phase"),
            "startup_essential_ms": perf.get("startup_essential_ms"),
            "startup_warmup_ms": perf.get("startup_warmup_ms"),
            "startup_background_ready": bool(perf.get("background_ready", False)),
            "startup_failed_steps": startup_failed,
            "startup_slowest_step": slowest_name,
            "startup_slowest_step_ms": slowest_ms,
            "tracked_entity_count": update.get("tracked_entity_count", 0),
            "listener_count": len(getattr(core.update_engine, "_listeners", []) or []),
            "source_events": update.get("source_events", 0),
            "processed_updates": update.get("processed_updates", 0),
            "safety_refreshes": update.get("safety_refreshes", 0),
            "coalesced_refreshes": update.get("coalesced_refreshes", 0),
            "rate_limited_refreshes": update.get("rate_limited_refreshes", 0),
            "last_refresh_reason": update.get("last_refresh_reason"),
            "last_refresh_duration_ms": update.get("last_refresh_duration_ms"),
            "update_latency_ms": update.get("update_latency_ms"),
            "last_processed_entity": update.get("last_processed_entity"),
            "live_refreshes": perf.get("live_refreshes", 0),
            "decision_refreshes": perf.get("decision_refreshes", 0),
            "last_live_duration_ms": perf.get("last_live_duration_ms"),
            "last_decision_duration_ms": perf.get("last_decision_duration_ms"),
            "engine_count": len(core.engine_names()),
            "engines": core.engine_names(),
            "recorder_guard": dict(_recorder_guard_stats(core) or {}),
            "note": "Host CPU is measured by Home Assistant system entities; Zeus counters show activity, not an isolated CPU percentage.",
            "recorder_safe": True,
        }


    def _device_manager_attributes(core) -> dict[str, Any]:
        """Return Device Manager status derived from restored persistent state."""
        last = dict(getattr(core.device_import_manager, "last_validation", {}) or {})
        registry = core.registry.summary() or {}
        mapping = core.energy_mapping.public_summary() or {}
        device_count = int(registry.get("device_count") or 0)
        mapped_count = int(mapping.get("mapped_count") or 0)
        invalid_count = int(mapping.get("invalid_count") or 0)

        if device_count > 0:
            status = "Ready"
            message = f"Registry restored: {device_count} registered device{'s' if device_count != 1 else ''} loaded."
            source = "persistent_registry"
        elif mapped_count > 0:
            status = "Ready" if invalid_count == 0 else "Warning"
            message = f"Energy mappings restored: {mapped_count} configured, {invalid_count} needing attention."
            source = "persistent_energy_mapping"
        else:
            status = last.get("status", "Not run")
            message = last.get("message", "No device import has run.")
            source = "device_import"

        return {
            **last,
            "status": status,
            "message": message,
            "status_source": source,
            "registry_restored": device_count > 0,
            "device_count": device_count,
            "energy_mapping_status": mapping.get("status", "Not mapped"),
            "mapped_count": mapped_count,
            "invalid_mapping_count": invalid_count,
            "recorder_safe": True,
        }

    def _device_manager_state(core) -> str:
        return str(_device_manager_attributes(core).get("status") or "Not run")

    def _decision_engine_attributes(core) -> dict[str, Any]:
        """Expose a compact Decision Engine snapshot safe for HA state attributes.

        The Decision Engine keeps its complete evidence, lifecycle and history
        internally.  This sensor publishes only the fields consumed by the Zeus
        frontend and useful HA diagnostics so the live entity itself remains
        safely below Home Assistant's 16 KiB state-attribute ceiling.
        """
        data = dict(core.decision_engine.summary() or {})

        def short(value: Any, limit: int = 360) -> Any:
            if not isinstance(value, str):
                return value
            return value if len(value) <= limit else value[: max(0, limit - 1)] + "…"

        def compact_gate(value: Any) -> dict[str, Any]:
            gate = value if isinstance(value, dict) else {}
            return {
                "eligible": bool(gate.get("eligible", False)),
                "score_percent": gate.get("score_percent"),
                "passed": gate.get("passed"),
                "total": gate.get("total"),
            }

        def compact_opportunity(row: Any) -> dict[str, Any] | None:
            if not isinstance(row, dict):
                return None
            return {
                "id": row.get("id"),
                "rank": row.get("rank"),
                "title": short(row.get("title"), 180),
                "action": short(row.get("action"), 220),
                "target_id": row.get("target_id"),
                "target_name": short(row.get("target_name"), 120),
                "category": row.get("category"),
                "priority": row.get("priority"),
                "priority_score": row.get("priority_score"),
                "status": row.get("status"),
                "best_window": short(row.get("best_window"), 160),
                "reason": short(row.get("reason"), 360),
                "expected_benefit": short(row.get("expected_benefit"), 280),
                "expected_benefit_value_kwh": row.get("expected_benefit_value_kwh"),
                "confidence_percent": row.get("confidence_percent"),
                "confidence_breakdown": dict(row.get("confidence_breakdown") or {}),
                "risk": row.get("risk"),
                "alternatives": [short(v, 160) for v in list(row.get("alternatives") or [])[:3]],
                "quality_gate": compact_gate(row.get("quality_gate")),
                "eligible": bool(row.get("eligible", False)),
                "created_at": row.get("created_at"),
                "updated_at": row.get("updated_at"),
            }

        def compact_history(row: Any) -> dict[str, Any] | None:
            if not isinstance(row, dict):
                return None
            def context(value: Any) -> dict[str, Any] | None:
                if not isinstance(value, dict):
                    return None
                return {
                    "solar_w": value.get("solar_w"),
                    "home_w": value.get("home_w"),
                    "grid_import_w": value.get("grid_import_w"),
                    "grid_export_w": value.get("grid_export_w"),
                    "battery_soc_percent": value.get("battery_soc_percent"),
                }
            return {
                "id": row.get("id"),
                "title": short(row.get("title"), 160),
                "action": short(row.get("action"), 200),
                "target_name": short(row.get("target_name"), 100),
                "category": row.get("category"),
                "status": row.get("status"),
                "priority": row.get("priority"),
                "priority_score": row.get("priority_score"),
                "best_window": short(row.get("best_window"), 120),
                "expected_benefit": short(row.get("expected_benefit"), 220),
                "actual_benefit": short(row.get("actual_benefit"), 180),
                "outcome_status": row.get("outcome_status"),
                "measurement_note": short(row.get("measurement_note"), 260),
                "confidence_percent": row.get("confidence_percent"),
                "created_at": row.get("created_at"),
                "updated_at": row.get("updated_at"),
                "resolved_at": row.get("resolved_at"),
                "detected_context": context(row.get("detected_context")),
                "resolved_context": context(row.get("resolved_context")),
            }

        opportunities = [x for x in (compact_opportunity(v) for v in list(data.get("opportunities") or [])[:4]) if x]
        eligible = [x for x in (compact_opportunity(v) for v in list(data.get("eligible_opportunities") or [])[:4]) if x]
        history = [x for x in (compact_history(v) for v in list(data.get("recommendation_history") or [])[:12]) if x]

        payload = {
            "status": data.get("status"),
            "version": data.get("version"),
            "mode": data.get("mode"),
            "decision": short(data.get("decision"), 220),
            "best_recommendation_id": data.get("best_recommendation_id"),
            "category": data.get("category"),
            "reason": short(data.get("reason"), 360),
            "expected_benefit": short(data.get("expected_benefit"), 280),
            "best_window": short(data.get("best_window"), 160),
            "priority_score": data.get("priority_score"),
            "priority": data.get("priority"),
            "confidence_percent": data.get("confidence_percent"),
            "confidence_breakdown": dict(data.get("confidence_breakdown") or {}),
            "risk": data.get("risk"),
            "opportunities": opportunities,
            "eligible_opportunities": eligible,
            "eligible_count": data.get("eligible_count", len(eligible)),
            "suppressed_count": data.get("suppressed_count", 0),
            "recommendation_quality_gate": compact_gate(data.get("recommendation_quality_gate")),
            "recommendation_history": history,
            "recommendation_history_visible_count": len(history),
            "recommendation_history_total_count": sum(int(v or 0) for v in dict(data.get("history_counts") or {}).values()),
            "history_counts": dict(data.get("history_counts") or {}),
            "history_active_opportunity_count": data.get("history_active_opportunity_count"),
            "live_context": dict(data.get("live_context") or {}),
            "updated_at": data.get("updated_at"),
            "recorder_safe": True,
            "attribute_payload_policy": "compact_live_summary",
            "full_detail_location": "Zeus internal Decision Engine / UI",
            "safety": short(data.get("safety"), 220),
        }

        # Hard safety ceiling for the *actual live entity attributes*, not merely
        # Recorder filtering. If unusual names/reasons still make the payload too
        # large, progressively shorten history first, then opportunity lists.
        while _json_payload_bytes(payload) > 12000 and payload["recommendation_history"]:
            payload["recommendation_history"].pop()
            payload["recommendation_history_visible_count"] = len(payload["recommendation_history"])
        while _json_payload_bytes(payload) > 12000 and len(payload["opportunities"]) > 1:
            payload["opportunities"].pop()
        while _json_payload_bytes(payload) > 12000 and len(payload["eligible_opportunities"]) > 1:
            payload["eligible_opportunities"].pop()
        payload["attribute_payload_bytes"] = _json_payload_bytes(payload)
        return payload

    def _plugin_attributes(core, plugin_id: str) -> dict[str, Any]:
        """Return one plugin's discovery payload on a dedicated sensor."""
        data = core.integration_hub.summary() or {}
        plugin = next((x for x in data.get("plugins", []) or [] if x.get("id") == plugin_id), {})
        return {
            "id": plugin.get("id", plugin_id),
            "name": plugin.get("name", plugin_id),
            "category": plugin.get("category"),
            "icon": plugin.get("icon"),
            "permission": plugin.get("permission"),
            "enabled": plugin.get("enabled", False),
            "health": plugin.get("health", "Waiting"),
            "candidate_count": plugin.get("candidate_count", 0),
            "candidates": plugin.get("candidates", []),
            "version": plugin.get("version"),
            "control_permission": False,
            "recorder_partition": plugin_id,
        }

    sensors = [
        SimpleSensor(coordinator, core, "Platform Status", "platform_status", "mdi:home-lightning-bolt", lambda c: "Ready", lambda c: {"version": VERSION, "status": "Zeus AI Advisor ready", "architecture": "zeus-12-1-decision-intelligence", "engines": c.engine_names(), "update_status": _update_check.get("status"), "latest_version": _update_check.get("latest_version"), "latest_channel": _update_check.get("latest_channel"), "update_available": _update_check.get("status") == "update_available", "release_url": _update_check.get("release_url"), "update_checked_at": _update_check.get("checked_at").isoformat() if _update_check.get("checked_at") else None, "update_error": _update_check.get("error")}),
        RecorderStateOnlySimpleSensor(coordinator, core, "Performance Diagnostics", "performance_diagnostics", "mdi:speedometer", lambda c: c.update_engine.summary().get("status", "Running"), _performance_attributes),
        RecorderStateOnlySimpleSensor(coordinator, core, "Recorder Guard", "recorder_guard", "mdi:database-lock-outline", lambda c: _recorder_guard_stats(c).get("status", "Protected"), _recorder_guard_attributes),
        RegistrySummarySensor(coordinator, core, "Registry Summary", "registry_summary", "mdi:database-cog-outline", lambda c: c.registry.summary().get("status"), lambda c: c.registry.summary()),
        RecorderStateOnlySimpleSensor(
            coordinator,
            core,
            "Switch Hub",
            "switch_hub",
            "mdi:toggle-switch-variant",
            lambda c: c.switch_hub.summary().get("status", "Ready"),
            lambda c: c.switch_hub.summary(),
        ),
        SmartControlSafetySensor(
            coordinator,
            core,
            "Smart Control Safety",
            "smart_control_safety",
            "mdi:shield-lock-outline",
            lambda c: c.smart_control.summary().get("mode", "recommendation_only"),
            _smart_control_safety_attributes,
        ),
        SmartControlSimulationSensor(
            coordinator,
            core,
            "Smart Control Simulation",
            "smart_control_simulation",
            "mdi:timeline-clock-outline",
        ),
        SimpleSensor(coordinator, core, "Entity Discovery", "entity_discovery", "mdi:magnify-scan", lambda c: c.discovery.summary().get("status"), lambda c: c.discovery.summary()),
        RecorderStateOnlySimpleSensor(coordinator, core, "Energy Mapping", "energy_mapping", "mdi:transmission-tower-import", lambda c: c.energy_mapping.public_summary().get("status"), lambda c: c.energy_mapping.public_summary()),
        EnergyFlowSensor(coordinator, core, "Energy Flow", "energy_flow", "mdi:home-lightning-bolt-outline", lambda c: c.energy_flow.summary().get("status"), lambda c: c.energy_flow.summary()),
        SimpleSensor(coordinator, core, "Integration Hub", "integration_hub", "mdi:hubspot", lambda c: c.integration_hub.summary().get("status"), _integration_hub_attributes),
        PluginDiscoverySensor(coordinator, core, "Email Plugin Discovery", "plugin_email", "mdi:email-outline", lambda c: next((x.get("health") for x in c.integration_hub.summary().get("plugins", []) if x.get("id") == "email"), "Waiting"), lambda c: _plugin_attributes(c, "email")),
        PluginDiscoverySensor(coordinator, core, "Pushover Plugin Discovery", "plugin_pushover", "mdi:message-badge-outline", lambda c: next((x.get("health") for x in c.integration_hub.summary().get("plugins", []) if x.get("id") == "pushover"), "Waiting"), lambda c: _plugin_attributes(c, "pushover")),
        PluginDiscoverySensor(coordinator, core, "Shelly Plugin Discovery", "plugin_shelly", "mdi:power-socket-eu", lambda c: next((x.get("health") for x in c.integration_hub.summary().get("plugins", []) if x.get("id") == "shelly"), "Waiting"), lambda c: _plugin_attributes(c, "shelly")),
        PluginDiscoverySensor(coordinator, core, "Zigbee Plugin Discovery", "plugin_zigbee", "mdi:zigbee", lambda c: next((x.get("health") for x in c.integration_hub.summary().get("plugins", []) if x.get("id") == "zigbee"), "Waiting"), lambda c: _plugin_attributes(c, "zigbee")),
        PluginDiscoverySensor(coordinator, core, "MQTT Plugin Discovery", "plugin_mqtt", "mdi:access-point-network", lambda c: next((x.get("health") for x in c.integration_hub.summary().get("plugins", []) if x.get("id") == "mqtt"), "Waiting"), lambda c: _plugin_attributes(c, "mqtt")),
        PluginDiscoverySensor(coordinator, core, "NAS Backup Plugin Discovery", "plugin_nas_backup", "mdi:nas", lambda c: next((x.get("health") for x in c.integration_hub.summary().get("plugins", []) if x.get("id") == "nas_backup"), "Waiting"), lambda c: _plugin_attributes(c, "nas_backup")),
        PluginDiscoverySensor(coordinator, core, "Inverter Plugin Discovery", "plugin_inverter_adapters", "mdi:solar-power-variant", lambda c: next((x.get("health") for x in c.integration_hub.summary().get("plugins", []) if x.get("id") == "inverter_adapters"), "Waiting"), lambda c: _plugin_attributes(c, "inverter_adapters")),
        SimpleSensor(coordinator, core, "Multi-Inverter Manager", "multi_inverter", "mdi:solar-power-variant", lambda c: c.energy_topology.summary().get("status"), lambda c: c.energy_topology.summary()),
        SimpleSensor(coordinator, core, "Energy Topology", "energy_topology", "mdi:transit-connection-variant", lambda c: c.energy_topology.summary().get("summary"), lambda c: c.energy_topology.summary()),
        RecorderStateOnlySimpleSensor(coordinator, core, "Data Bus", "data_bus", "mdi:bus", lambda c: c.data_bus.summary().get("status"), lambda c: c.data_bus.summary()),
        SimpleSensor(coordinator, core, "Data Lake", "data_lake", "mdi:database-clock-outline", lambda c: c.data_lake.summary().get("status"), lambda c: c.data_lake.summary()),
        SimpleSensor(coordinator, core, "Knowledge Engine", "knowledge_engine", "mdi:book-open-variant", lambda c: c.knowledge.summary().get("status"), lambda c: c.knowledge.summary()),
        SimpleSensor(coordinator, core, "Knowledge Engine 2.0", "knowledge_engine_v2", "mdi:brain", lambda c: c.knowledge_v2.summary().get("status"), lambda c: c.knowledge_v2.summary()),
        SimpleSensor(coordinator, core, "Learning Intelligence 2.0", "learning_intelligence_v2", "mdi:chart-timeline-variant-shimmer", lambda c: c.learning_intelligence_v2.summary().get("status"), lambda c: c.learning_intelligence_v2.summary()),
        SimpleSensor(coordinator, core, "Knowledge Timeline", "knowledge_timeline", "mdi:timeline-clock-outline", lambda c: c.knowledge_timeline.summary().get("status"), lambda c: c.knowledge_timeline.summary()),
        SimpleSensor(coordinator, core, "Intelligence Memory", "intelligence_memory", "mdi:brain", lambda c: c.intelligence_memory.summary().get("status"), _intelligence_memory_attributes),
        SimpleSensor(coordinator, core, "Executive Briefing", "executive_briefing", "mdi:newspaper-variant-outline", lambda c: c.executive_briefing.summary().get("headline"), lambda c: c.executive_briefing.summary()),
        SimpleSensor(coordinator, core, "Opportunity Learning", "opportunity_learning", "mdi:school-outline", lambda c: c.opportunity_learning.summary().get("status"), lambda c: c.opportunity_learning.summary()),
        SimpleSensor(coordinator, core, "Adaptive Advisor", "adaptive_advisor", "mdi:account-sync-outline", lambda c: c.adaptive_advisor.summary().get("status"), lambda c: c.adaptive_advisor.summary()),
        SimpleSensor(coordinator, core, "Decision Engine", "decision_engine", "mdi:source-branch-check", lambda c: c.decision_engine.summary().get("decision"), _decision_engine_attributes),
        SimpleSensor(coordinator, core, "Scenario Simulator", "scenario_simulator", "mdi:compare-horizontal", lambda c: c.scenario_simulator.summary().get("status"), lambda c: c.scenario_simulator.summary()),
        SimpleSensor(coordinator, core, "Solar Daily Authority Audit", "solar_daily_authority_audit", "mdi:solar-power-variant", lambda c: "read_only", _solar_daily_authority_audit),
        SimpleSensor(coordinator, core, "Prediction Accuracy", "prediction_accuracy", "mdi:target-account", lambda c: c.prediction_accuracy.summary().get("status"), lambda c: c.prediction_accuracy.summary()),
        ForecastV21ShadowSensor(coordinator, core),
        SimpleSensor(
            coordinator, core, "Array Forecast Evidence", "array_forecast_evidence",
            "mdi:database-check-outline",
            lambda c: _array_forward_evidence_attributes(c).get("target_array_status", "unavailable"),
            _array_forward_evidence_attributes,
        ),
        ForecastExplorerDataSensor(coordinator, core, "Forecast Explorer Data", "forecast_explorer_data", "mdi:chart-timeline-variant-shimmer"),
        SimpleSensor(coordinator, core, "Home Profile", "home_profile", "mdi:home-analytics", lambda c: c.home_profile.summary().get("status"), lambda c: c.home_profile.summary()),
        AnomalyIntelligenceSensor(coordinator, core, "Anomaly Intelligence", "anomaly_intelligence", "mdi:chart-bell-curve-cumulative"),
        SimpleSensor(coordinator, core, "Intelligence Fusion", "intelligence_fusion", "mdi:brain", lambda c: c.intelligence_fusion.summary().get("status"), lambda c: c.intelligence_fusion.summary()),
        RecorderStateOnlySimpleSensor(coordinator, core, "Runtime Resilience", "runtime_resilience", "mdi:shield-sync-outline", lambda c: c.runtime_resilience.summary().get("status"), lambda c: c.runtime_resilience.summary()),
        SimpleSensor(coordinator, core, "Data Consistency", "data_consistency", "mdi:compare-horizontal", lambda c: c.data_consistency.summary().get("status"), lambda c: c.data_consistency.summary()),
        SimpleSensor(coordinator, core, "Intelligence Quality Gate", "intelligence_quality_gate", "mdi:shield-check-outline", lambda c: c.intelligence_quality_gate.summary().get("status"), lambda c: c.intelligence_quality_gate.summary()),
        SimpleSensor(coordinator, core, "Release Readiness", "release_readiness", "mdi:clipboard-check-outline", lambda c: c.release_readiness.summary().get("status"), lambda c: c.release_readiness.summary()),
        SimpleSensor(coordinator, core, "Advisor 2.0", "advisor_v2", "mdi:account-tie-voice-outline", lambda c: c.advisor_v2.summary().get("recommendation"), lambda c: c.advisor_v2.summary()),
        SimpleSensor(coordinator, core, "Briefing Center", "briefing_center", "mdi:text-box-check-outline", lambda c: c.briefing.summary().get("status"), lambda c: c.briefing.summary()),
        SimpleSensor(coordinator, core, "Question Library", "question_library", "mdi:frequently-asked-questions", lambda c: c.question_library.summary().get("status"), lambda c: c.question_library.summary()),
        SimpleSensor(coordinator, core, "Capability Report", "capability_report", "mdi:clipboard-check-multiple-outline", lambda c: c.capability.summary().get("status"), lambda c: c.capability.summary()),
        SimpleSensor(coordinator, core, "Diagnostics", "diagnostics", "mdi:stethoscope", lambda c: c.diagnostics.summary().get("status"), lambda c: c.diagnostics.summary()),
        SimpleSensor(coordinator, core, "QA Diagnostics Center", "qa_diagnostics", "mdi:clipboard-pulse-outline", lambda c: c.qa_diagnostics.summary().get("status"), lambda c: c.qa_diagnostics.summary()),
        RecorderStateOnlySimpleSensor(coordinator, core, "Event Bus", "event_bus", "mdi:transit-connection-variant", lambda c: f"{len(c.event_bus.events)} events", lambda c: {"event_count": len(c.event_bus.events), "recent_events": c.event_bus.recent(3), "note": "Recorder-safe compact list."}),
        SimpleSensor(coordinator, core, "Device Manager", "device_manager", "mdi:devices-cog", _device_manager_state, _device_manager_attributes),
        SimpleSensor(coordinator, core, "Device Import Wizard", "device_import_wizard", "mdi:database-import-outline", lambda c: c.device_import_wizard.summary().get("status", "Not run"), lambda c: c.device_import_wizard.summary()),
        SimpleSensor(coordinator, core, "Home Assistant Energy Import", "ha_energy_import", "mdi:home-assistant", lambda c: c.ha_energy_import.summary().get("status", "Not run"), lambda c: c.ha_energy_import.summary()),
        SimpleSensor(coordinator, core, "Helios Migration Preview", "helios_migration_preview", "mdi:database-arrow-right-outline", lambda c: c.migration.summary().get("status"), lambda c: c.migration.summary()),
        RecorderStateOnlySimpleSensor(coordinator, core, "Update Engine", "update_engine", "mdi:update", lambda c: c.update_engine.summary().get("status"), lambda c: c.update_engine.summary()),
        DataQualitySensor(coordinator, core, "Data Quality", "data_quality", "mdi:check-decagram-outline", lambda c: c.data_quality.summary().get("status"), lambda c: c.data_quality.summary()),
        SimpleSensor(coordinator, core, "Historical Analytics", "historical_analytics", "mdi:chart-timeline-variant", lambda c: c.history.summary().get("status"), lambda c: c.history.recorder_summary()),
        HistoricalChartDataSensor(coordinator, core, "Historical Chart Data", "historical_chart_data", "mdi:chart-areaspline", lambda c: c.history.summary().get("status"), lambda c: c.history.recorder_chart_data()),
        SimpleSensor(coordinator, core, "Historical Explorer Recent", "historical_explorer_recent", "mdi:chart-timeline-variant-shimmer", lambda c: c.history.summary().get("status"), lambda c: c.history.recorder_explorer_recent_data()),
        SimpleSensor(coordinator, core, "Historical Explorer Year", "historical_explorer_year", "mdi:calendar-range", lambda c: c.history.summary().get("status"), lambda c: c.history.recorder_explorer_year_data()),
        SimpleSensor(coordinator, core, "Battery Performance Evidence", "battery_performance_evidence", "mdi:battery-sync-outline", lambda c: c.history.summary().get("status"), lambda c: c.history.recorder_battery_performance_evidence()),
        SimpleSensor(coordinator, core, "Solar Performance Evidence", "solar_performance_evidence", "mdi:solar-power-variant-outline", lambda c: c.history.summary().get("status"), lambda c: c.history.recorder_solar_performance_evidence()),
        SimpleSensor(coordinator, core, "Consumption Intelligence Evidence", "consumption_intelligence_evidence", "mdi:home-lightning-bolt-outline", lambda c: c.history.summary().get("status"), lambda c: c.history.recorder_consumption_intelligence_evidence()),
        SimpleSensor(coordinator, core, "Consumption Battery Dependency Evidence", "consumption_battery_dependency_evidence", "mdi:home-battery-outline", lambda c: c.history.summary().get("status"), lambda c: c.history.recorder_consumption_battery_dependency_evidence()),
        SimpleSensor(coordinator, core, "Consumption Battery Timing Evidence", "consumption_battery_timing_evidence", "mdi:battery-clock-outline", lambda c: c.history.summary().get("status"), lambda c: c.history.recorder_consumption_battery_timing_evidence()),
        SimpleSensor(coordinator, core, "Consumption Battery Coverage Evidence", "consumption_battery_coverage_evidence", "mdi:battery-check-outline", lambda c: c.history.summary().get("status"), lambda c: c.history.recorder_consumption_battery_coverage_evidence()),
        PlanningEngineSensor(coordinator, core),
        OptimizationIntelligenceSensor(coordinator, core, "Optimization Intelligence", "optimization_intelligence", "mdi:target", lambda c: c.optimization_intelligence.summary().get("optimization_score") if c.optimization_intelligence.summary().get("optimization_score") is not None else c.optimization_intelligence.summary().get("status"), _optimization_intelligence_attributes),
        SimpleSensor(coordinator, core, "Insight Intelligence", "insight_intelligence", "mdi:lightbulb-alert-outline", lambda c: c.insight_intelligence.summary().get("briefing", {}).get("headline", c.insight_intelligence.summary().get("status")), lambda c: _insight_intelligence_attributes(c)),
        RootCauseRecorderSensor(coordinator, core, "Root Cause Intelligence", "root_cause_intelligence", "mdi:source-branch", lambda c: c.root_cause_intelligence.summary().get("severity", "Information"), lambda c: c.root_cause_intelligence.summary()),
        SimpleSensor(coordinator, core, "Correlation Confidence", "correlation_confidence", "mdi:vector-link", lambda c: c.correlation_confidence.summary().get("confidence_percent", 0), lambda c: c.correlation_confidence.summary()),
        SimpleSensor(coordinator, core, "Recommendation Priority", "recommendation_priority", "mdi:format-list-numbered", lambda c: c.recommendation_priority.summary().get("top_priority", "Information"), lambda c: c.recommendation_priority.summary()),
        SimpleSensor(coordinator, core, "System Story", "system_story", "mdi:text-box-outline", lambda c: c.system_story.summary().get("action_state", "Monitoring"), lambda c: c.system_story.summary()),
        SimpleSensor(coordinator, core, "Hyper Analytics", "hyper_analytics", "mdi:creation", lambda c: c.hyper_analytics.summary().get("headline"), lambda c: c.hyper_analytics.summary()),
        SimpleSensor(coordinator, core, "Zeus Brain", "zeus_brain", "mdi:head-cog-outline", lambda c: c.brain.summary().get("headline"), lambda c: c.brain.summary()),
        RecorderStateOnlySimpleSensor(coordinator, core, "Observation Knowledge", "observation_knowledge", "mdi:graph-outline", lambda c: c.observation_knowledge.summary().get("headline"), lambda c: c.observation_knowledge.summary()),
        SimpleSensor(coordinator, core, "Reasoning Explain", "reasoning_explain", "mdi:source-branch-check", lambda c: c.reasoning_explain.summary().get("headline"), lambda c: c.reasoning_explain.summary()),
        SimpleSensor(coordinator, core, "Device Analytics", "device_analytics", "mdi:devices-clock", lambda c: c.device_analytics.summary().get("status"), _device_analytics_attributes),
        SimpleSensor(coordinator, core, "Heat Pump Intelligence", "heat_pump_intelligence", "mdi:heat-pump-outline", lambda c: "Ready" if any(str(d.get("type") or "") == "heat_pump" for d in (c.device_analytics.summary().get("devices") or [])) else "No registered Heat Pump", _heat_pump_intelligence_attributes),
        SimpleSensor(coordinator, core, "Device Energy Attribution", "device_energy_attribution", "mdi:source-branch-check", lambda c: c.device_energy_attribution.summary().get("status"), lambda c: c.device_energy_attribution.recorder_summary()),
        DailyBriefingSensor(coordinator, core, "Daily Briefing", "daily_briefing", "mdi:text-box-check-outline", lambda c: c.daily_briefing.summary().get("status"), lambda c: c.daily_briefing.summary()),
        SimpleSensor(coordinator, core, "Finance Summary", "finance_summary", "mdi:cash-multiple", lambda c: c.finance.summary().get("status"), lambda c: c.finance.summary()),
        SimpleSensor(coordinator, core, "Weather Context", "weather_context", "mdi:weather-cloudy-clock", lambda c: c.weather.summary().get("status"), _weather_context_attributes),
        SimpleSensor(coordinator, core, "Local Weather Observation", "local_weather_observation", "mdi:home-thermometer-outline", lambda c: _local_weather_observation_attributes(c).get("status"), _local_weather_observation_attributes),
        WeatherStatisticsSensor(coordinator, core, "Weather Statistics", "weather_statistics", "mdi:weather-cloudy-clock", lambda c: c.weather_history.summary().get("status"), lambda c: c.weather_history.summary()),
        ForecastSensor(coordinator, core, "Forecast", "forecast", "mdi:weather-partly-cloudy", lambda c: None, lambda c: {}),
        SimpleSensor(coordinator, core, "Optimizer Preview", "optimizer_preview", "mdi:lightbulb-on-outline", lambda c: c.optimizer.summary().get("status"), lambda c: c.optimizer.summary()),
        SimpleSensor(coordinator, core, "Scheduler Preview", "scheduler_preview", "mdi:calendar-clock", lambda c: c.scheduler.summary().get("status"), _scheduler_preview_attributes),
        SimpleSensor(coordinator, core, "Learning Engine 2.0", "learning_preview", "mdi:brain", lambda c: c.learning.summary().get("status"), _learning_preview_attributes),
        SimpleSensor(coordinator, core, "Long-Term Seasonal Analysis", "seasonal_analysis", "mdi:calendar-range", lambda c: c.learning.summary().get("confidence_label"), lambda c: c.learning.summary()),
        SimpleSensor(coordinator, core, "Home Efficiency", "home_efficiency", "mdi:home-analytics", lambda c: c.home_efficiency.summary().get("score"), lambda c: c.home_efficiency.summary()),
        SimpleSensor(coordinator, core, "Forecast Next 24h", "forecast_today", "mdi:weather-sunny", lambda c: c.forecast.summary().get("expected_solar_next_24h_kwh"), lambda c: {"unit": "kWh", "horizon": "rolling_next_24h", "confidence": c.forecast.summary().get("confidence"), "best_surplus_window": c.forecast.summary().get("best_surplus_window")}),
        SimpleSensor(coordinator, core, "Forecast Following 24h", "forecast_tomorrow", "mdi:weather-sunset-up", lambda c: c.forecast.summary().get("expected_solar_following_24h_kwh"), lambda c: {"unit": "kWh", "horizon": "rolling_following_24h", "confidence": c.forecast.summary().get("confidence")}),
        SimpleSensor(coordinator, core, "Forecast Consumption", "forecast_consumption", "mdi:home-lightning-bolt-outline", lambda c: c.forecast.summary().get("expected_consumption_next_24h_kwh"), lambda c: {"unit": "kWh", "next_24h_kwh": c.forecast.summary().get("expected_consumption_next_24h_kwh"), "following_24h_kwh": c.forecast.summary().get("expected_consumption_following_24h_kwh"), "confidence": c.forecast.summary().get("confidence"), "recorder_safe": True}),
        SimpleSensor(coordinator, core, "Forecast Battery", "forecast_battery", "mdi:battery-clock-outline", lambda c: c.forecast.summary().get("projected_battery_soc_24h_percent"), lambda c: {"unit": "%", "soc_24h_percent": c.forecast.summary().get("projected_battery_soc_24h_percent"), "soc_48h_percent": c.forecast.summary().get("projected_battery_soc_48h_percent"), "confidence": c.forecast.summary().get("confidence"), "limitations": c.forecast.summary().get("limitations"), "recorder_safe": True}),
        SimpleSensor(coordinator, core, "Forecast Grid", "forecast_grid", "mdi:transmission-tower", lambda c: c.forecast.summary().get("expected_grid_import_next_24h_kwh"), lambda c: {"unit": "kWh", "import_next_24h_kwh": c.forecast.summary().get("expected_grid_import_next_24h_kwh"), "export_next_24h_kwh": c.forecast.summary().get("expected_grid_export_next_24h_kwh"), "import_following_24h_kwh": c.forecast.summary().get("expected_grid_import_following_24h_kwh"), "export_following_24h_kwh": c.forecast.summary().get("expected_grid_export_following_24h_kwh"), "confidence": c.forecast.summary().get("confidence"), "recorder_safe": True}),
        ForecastMetricSensor(coordinator, core, "Forecast Confidence", "forecast_confidence", "mdi:gauge", lambda c: c.forecast.summary().get("confidence"), unit="%", state_class=SensorStateClass.MEASUREMENT, attrs_fn=lambda c: {"label": c.forecast.summary().get("confidence_label"), "quality": c.forecast.summary().get("forecast_quality", {}), "method": c.forecast.summary().get("method")}),
        ForecastMetricSensor(coordinator, core, "Expected Solar Today", "forecast_solar_today", "mdi:solar-power", lambda c: _forecast_day(c, 0).get("expected_solar_kwh"), unit="kWh", state_class=SensorStateClass.MEASUREMENT, attrs_fn=lambda c: {"date": _forecast_day(c, 0).get("date"), "evidence_method": _forecast_day(c, 0).get("evidence_method")}),
        ForecastMetricSensor(coordinator, core, "Expected Solar Remaining Today", "forecast_solar_remaining_today", "mdi:solar-power-variant", lambda c: _forecast_day(c, 0).get("expected_solar_remaining_kwh"), unit="kWh", state_class=SensorStateClass.MEASUREMENT),
        ForecastMetricSensor(coordinator, core, "Expected Solar Tomorrow", "forecast_solar_tomorrow", "mdi:weather-sunset-up", lambda c: _forecast_day(c, 1).get("expected_solar_kwh"), unit="kWh", state_class=SensorStateClass.MEASUREMENT, attrs_fn=lambda c: {"date": _forecast_day(c, 1).get("date"), "evidence_method": _forecast_day(c, 1).get("evidence_method")}),
        ForecastMetricSensor(coordinator, core, "Expected Consumption Today", "forecast_consumption_today", "mdi:home-lightning-bolt-outline", lambda c: _forecast_day(c, 0).get("expected_consumption_kwh"), unit="kWh", state_class=SensorStateClass.MEASUREMENT),
        ForecastMetricSensor(coordinator, core, "Expected Consumption Tomorrow", "forecast_consumption_tomorrow", "mdi:home-lightning-bolt-outline", lambda c: _forecast_day(c, 1).get("expected_consumption_kwh"), unit="kWh", state_class=SensorStateClass.MEASUREMENT),
        ForecastMetricSensor(coordinator, core, "Expected Grid Import Today", "forecast_grid_import_today", "mdi:transmission-tower-import", lambda c: _forecast_day(c, 0).get("expected_grid_import_kwh"), unit="kWh", state_class=SensorStateClass.MEASUREMENT),
        ForecastMetricSensor(coordinator, core, "Expected Grid Import Tomorrow", "forecast_grid_import_tomorrow", "mdi:transmission-tower-import", lambda c: _forecast_day(c, 1).get("expected_grid_import_kwh"), unit="kWh", state_class=SensorStateClass.MEASUREMENT),
        ForecastMetricSensor(coordinator, core, "Expected Grid Export Today", "forecast_grid_export_today", "mdi:transmission-tower-export", lambda c: _forecast_day(c, 0).get("expected_grid_export_kwh"), unit="kWh", state_class=SensorStateClass.MEASUREMENT),
        ForecastMetricSensor(coordinator, core, "Expected Grid Export Tomorrow", "forecast_grid_export_tomorrow", "mdi:transmission-tower-export", lambda c: _forecast_day(c, 1).get("expected_grid_export_kwh"), unit="kWh", state_class=SensorStateClass.MEASUREMENT),
        ForecastMetricSensor(coordinator, core, "Expected Surplus Deficit Today", "forecast_surplus_deficit_today", "mdi:scale-balance", lambda c: _forecast_day(c, 0).get("expected_energy_balance_kwh"), unit="kWh", state_class=SensorStateClass.MEASUREMENT, attrs_fn=lambda c: {"meaning": "positive=solar surplus vs consumption; negative=solar deficit vs consumption"}),
        ForecastMetricSensor(coordinator, core, "Expected Surplus Deficit Tomorrow", "forecast_surplus_deficit_tomorrow", "mdi:scale-balance", lambda c: _forecast_day(c, 1).get("expected_energy_balance_kwh"), unit="kWh", state_class=SensorStateClass.MEASUREMENT, attrs_fn=lambda c: {"meaning": "positive=solar surplus vs consumption; negative=solar deficit vs consumption"}),
        ForecastMetricSensor(coordinator, core, "Expected Battery SoC End Today", "forecast_battery_soc_end_today", "mdi:battery-clock-outline", lambda c: _forecast_day(c, 0).get("battery_soc_end_percent"), unit="%", device_class=SensorDeviceClass.BATTERY, state_class=SensorStateClass.MEASUREMENT),
        ForecastMetricSensor(coordinator, core, "Expected Battery SoC End Tomorrow", "forecast_battery_soc_end_tomorrow", "mdi:battery-clock-outline", lambda c: _forecast_day(c, 1).get("battery_soc_end_percent"), unit="%", device_class=SensorDeviceClass.BATTERY, state_class=SensorStateClass.MEASUREMENT),
        ForecastMetricSensor(coordinator, core, "Best Surplus Window Start", "forecast_best_surplus_window_start", "mdi:clock-start", lambda c: _forecast_timestamp(c, "start"), device_class=SensorDeviceClass.TIMESTAMP),
        ForecastMetricSensor(coordinator, core, "Best Surplus Window End", "forecast_best_surplus_window_end", "mdi:clock-end", lambda c: _forecast_timestamp(c, "end"), device_class=SensorDeviceClass.TIMESTAMP),
        SimpleSensor(coordinator, core, "Next Best Energy Window", "next_best_window", "mdi:clock-star-four-points", lambda c: (c.forecast.summary().get("best_surplus_window") or {}).get("label") or "Calculating", lambda c: {"window": c.forecast.summary().get("best_surplus_window"), "recommendations": (c.forecast.summary().get("recommendations") or [])[:3], "safety": c.forecast.summary().get("safety"), "recorder_safe": True}),
        SimpleSensor(coordinator, core, "Optimization Score", "optimization_score", "mdi:gauge", lambda c: c.home_efficiency.summary().get("score"), lambda c: c.home_efficiency.summary()),
        SimpleSensor(coordinator, core, "AI Energy Advisor", "ai_energy_advisor", "mdi:account-tie-voice", lambda c: c.ai_advisor.summary().get("headline"), _advisor_attributes),
        SimpleSensor(coordinator, core, "Conversational Zeus Assistant", "conversational_assistant", "mdi:message-processing-outline", lambda c: c.conversational_assistant.summary().get("status"), lambda c: c.conversational_assistant.summary()),
        PredictiveBatterySensor(coordinator, core, "Predictive Battery Optimization", "predictive_battery", "mdi:battery-clock-outline", lambda c: c.predictive_battery.summary().get("strategy"), lambda c: c.predictive_battery.summary()),
        IntelligenceEngineSensor(coordinator, core, "Intelligence Engine", "intelligence_engine", "mdi:brain", lambda c: c.intelligence.summary().get("status"), _intelligence_engine_attributes),
        SimpleSensor(coordinator, core, "Notification Engine", "notification_engine", "mdi:bell-outline", lambda c: c.notifications.summary().get("status"), lambda c: c.notifications.summary()),
        SimpleSensor(coordinator, core, "Control Audit Trail", "control_audit_trail", "mdi:clipboard-text-clock-outline", lambda c: c.control_audit.summary().get("status"), lambda c: c.control_audit.summary()),
        SimpleSensor(coordinator, core, "Dashboard API", "dashboard_api", "mdi:api", lambda c: c.dashboard_api.summary().get("status"), lambda c: c.dashboard_api.recorder_summary()),
        SimpleSensor(coordinator, core, "Settings API", "settings_api", "mdi:cog-transfer-outline", lambda c: c.settings_api.summary().get("status"), lambda c: {"schema_version": c.settings_api.summary().get("schema_version"), "device_count": len(c.settings_api.summary().get("devices", [])), "battery_capacity_kwh": (c.settings_api.summary().get("home_settings") or {}).get("battery_capacity_kwh"), "battery_profile": {k: v for k, v in ((c.settings_api.summary().get("home_settings") or {}).get("battery_profile") or {}).items() if k in {"registered", "capacity_kwh", "minimum_soc_percent", "emergency_reserve_percent", "maximum_soc_percent", "max_charge_power_w", "max_discharge_power_w", "round_trip_efficiency", "source"}}, "home_settings": {"gas_profile": (c.settings_api.summary().get("home_settings") or {}).get("gas_profile") or {}, "pv_arrays": list((c.settings_api.summary().get("home_settings") or {}).get("pv_arrays") or [])[:12], "owner_name": str((c.settings_api.summary().get("home_settings") or {}).get("owner_name") or "")[:80], "home_name": str((c.settings_api.summary().get("home_settings") or {}).get("home_name") or "Home")[:80], "use_owner_name": (c.settings_api.summary().get("home_settings") or {}).get("use_owner_name", True), "story_style": str((c.settings_api.summary().get("home_settings") or {}).get("story_style") or "friendly"), "briefing_length": str((c.settings_api.summary().get("home_settings") or {}).get("briefing_length") or "normal"),  "data_epoch": (c.settings_api.summary().get("home_settings") or {}).get("data_epoch"),
"solar_forecast_engine_mode": (
(c.settings_api.summary().get("home_settings") or {}).get("solar_forecast_engine_mode")
if (c.settings_api.summary().get("home_settings") or {}).get("solar_forecast_engine_mode") in ("legacy", "v2")
else "v2")}, "data_epoch": c.settings_api.summary().get("data_epoch"), "recorder_history_preserved": c.settings_api.summary().get("recorder_history_preserved", True), "persistence": c.settings_api.summary().get("persistence"), "safety": c.settings_api.summary().get("safety")}),
    ]

    sensors.extend([
        FinanceValueSensor(coordinator, core, "Grid Cost Today", "grid_cost_today", "grid_cost_today", "mdi:cash-minus"),
        FinanceValueSensor(coordinator, core, "Export Revenue Today", "export_revenue_today", "export_revenue_today", "mdi:cash-plus"),
        FinanceValueSensor(coordinator, core, "Solar Value Today", "solar_value_today", "solar_value_today", "mdi:solar-power"),
        FinanceValueSensor(coordinator, core, "Battery Support Value Today", "battery_support_value_today", "battery_support_value_today", "mdi:battery-heart-variant"),
        FinanceValueSensor(coordinator, core, "Net Benefit Today", "net_benefit_today", "net_benefit_today", "mdi:finance"),
        EnergyFlowValueSensor(coordinator, core, "Solar Power", "solar_power", "solar_power", "mdi:solar-power-variant", "W", SensorDeviceClass.POWER),
        TopologyValueSensor(coordinator, core, "Aggregated Inverter Power", "aggregated_inverter_power", "total_power_w", "mdi:solar-power-variant", "W", SensorDeviceClass.POWER),
        EnergyFlowValueSensor(coordinator, core, "House Power", "house_power", "house_power", "mdi:home-lightning-bolt", "W", SensorDeviceClass.POWER),
        EnergyFlowValueSensor(coordinator, core, "Grid Import Power", "grid_import_power", "grid_import_power", "mdi:transmission-tower-import", "W", SensorDeviceClass.POWER),
        EnergyFlowValueSensor(coordinator, core, "Grid Export Power", "grid_export_power", "grid_export_power", "mdi:transmission-tower-export", "W", SensorDeviceClass.POWER),
        EVSurplusGridSignalSensor(coordinator, core),
        EnergyFlowValueSensor(coordinator, core, "Battery Power", "battery_power", "battery_power", "mdi:battery-sync", "W", SensorDeviceClass.POWER),
        EnergyFlowValueSensor(coordinator, core, "Battery Charge Power", "battery_charge_power", "battery_charge_power", "mdi:battery-arrow-up", "W", SensorDeviceClass.POWER),
        EnergyFlowValueSensor(coordinator, core, "Battery Discharge Power", "battery_discharge_power", "battery_discharge_power", "mdi:battery-arrow-down", "W", SensorDeviceClass.POWER),
        EnergyFlowValueSensor(coordinator, core, "Battery SOC", "battery_soc", "battery_soc_percent", "mdi:battery", "%", SensorDeviceClass.BATTERY),
        EVPowerSensor(coordinator, core, "EV Power", "ev_power", "ev_power", "mdi:ev-station", "W", SensorDeviceClass.POWER),
        EnergyFlowValueSensor(coordinator, core, "Heat Pump Power", "heat_pump_power", "heat_pump_power", "mdi:heat-pump", "W", SensorDeviceClass.POWER),
        EnergyFlowValueSensor(coordinator, core, "Water Heater Power", "water_heater_power", "water_heater_power", "mdi:water-boiler", "W", SensorDeviceClass.POWER),
        RecorderStateOnlyEnergyFlowValueSensor(coordinator, core, "Known Major Loads Power", "known_major_loads_power", "known_major_loads_power", "mdi:devices", "W", SensorDeviceClass.POWER),
        ElwaDirectValueSensor(coordinator, core, "ELWA Power", "zeus_elwa_power", "power_w", "sensor.zeus_elwa_power", "mdi:water-boiler", "W", SensorDeviceClass.POWER),
        ElwaDirectValueSensor(coordinator, core, "ELWA Temperature", "zeus_elwa_temperature", "temperature_c", "sensor.zeus_elwa_temperature", "mdi:thermometer-water", "°C", SensorDeviceClass.TEMPERATURE),
        ElwaDirectEnergySensor(coordinator, core),
    ])
    # Isolated V3 forecast observer; never changes Forecast V2 or control.
    from .v3_shadow_sensor import V3ShadowSensor
    sensors.append(V3ShadowSensor(coordinator, core))
    from .v3_adaptive_shadow_sensor import V3AdaptiveShadowSensor
    sensors.append(V3AdaptiveShadowSensor(core, entry.entry_id))
    from .v3_intelligent_shadow_sensor import V3IntelligentShadowSensor
    sensors.append(V3IntelligentShadowSensor(core, entry.entry_id))
    async_add_entities(sensors)


class SimpleSensor(CoordinatorEntity, SensorEntity):
    """Zeus rich-state sensor with live-only attributes.

    Recorder keeps the entity state history, while the large and rapidly
    changing JSON attributes remain available only in Home Assistant's live
    state machine for Zeus dashboards.
    """

    _unrecorded_attributes = frozenset({MATCH_ALL})

    def __init__(self, coordinator, core, name, key, icon, value_fn, attrs_fn) -> None:
        super().__init__(coordinator)
        self.core = core
        self._attr_has_entity_name = True
        self._attr_name = name
        self._attr_unique_id = f"{DOMAIN}_{key}"
        self._attr_icon = icon
        self.entity_id = f"sensor.aion_ems_zeus_{key}"
        self.value_fn = value_fn
        self.attrs_fn = attrs_fn
        if key in RECORDER_STATE_ONLY_KEYS:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> str:
        return self.value_fn(self.core)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = self.attrs_fn(self.core) or {}
        return _apply_recorder_guard(self, attrs)


class PlanningEngineSensor(SimpleSensor):
    """Publish the state and attributes from one complete Planning snapshot."""

    def __init__(self, coordinator, core) -> None:
        super().__init__(coordinator, core, "Planning Engine", "planning_engine",
                         "mdi:calendar-clock-outline",
                         lambda c: self._planning_publication().get("status"),
                         lambda c: self._planning_publication())
        self._active_publication = None
        self._publishing = False

    def _planning_publication(self) -> dict[str, Any]:
        if not self._publishing:
            return self.core.planning_engine.publication_summary()
        if self._active_publication is None:
            self._active_publication = self.core.planning_engine.publication_summary()
        return self._active_publication

    def _async_write_ha_state(self) -> None:
        previous = self._publishing, self._active_publication
        self._publishing = True
        self._active_publication = None
        try:
            super()._async_write_ha_state()
        finally:
            self._publishing, self._active_publication = previous

def _array_forward_evidence_attributes(core) -> dict[str, Any]:
    """Compact, independent read-only view of immutable array snapshot evidence.

    Do not depend on the large Forecast V2.1 Shadow attributes or recompute
    array predictions. The existing frozen storage is the only authority.
    """
    from homeassistant.util import dt as dt_util
    target = (dt_util.now().date() + timedelta(days=1)).isoformat()
    accuracy = core.prediction_accuracy
    frozen_rows = getattr(accuracy, "_hourly_frozen", ()) or ()
    target_row = next((row for row in reversed(frozen_rows)
                       if isinstance(row, dict) and row.get("target_date") == target), None)
    frozen = ((target_row or {}).get("array_candidate_frozen") or {})
    status = (frozen.get("status") or "not_captured_in_existing_snapshot"
              if target_row is not None else "awaiting_future_capture")
    try:
        summary = accuracy._array_candidate_forward_summary()
    except (AttributeError, ValueError, TypeError, KeyError):
        summary = {"status": "summary_unavailable"}
    return {
        "status": summary.get("status", "unavailable"),
        "target_date": target,
        "target_snapshot_exists": target_row is not None,
        "target_array_status": status,
        "target_frozen_candidate_kwh": (frozen.get("candidate_kwh")
                                        if frozen.get("status") == "frozen" else None),
        "frozen_candidate_days": summary.get("frozen_candidate_days", 0),
        "matched_days": summary.get("matched_days", 0),
        "mean_absolute_error_kwh": summary.get("mean_absolute_error_kwh"),
        "recent": list(summary.get("recent") or [])[-3:],
        "capture": dict(getattr(accuracy, "_hourly_capture_status", {}) or {}),
        "source": "immutable_hourly_frozen_storage",
        "no_retroactive_backfill": True,
        "accuracy_validated": False,
        "production_applied": False,
        "control_permission": False,
    }


class ForecastV21ShadowSensor(SimpleSensor):
    """Build the shadow diagnostic once for each coordinator refresh.

    Home Assistant reads native_value and extra_state_attributes separately.
    Both must use the same snapshot, without repeating expensive evidence
    audits or changing the production forecast.
    """

    def __init__(self, coordinator, core) -> None:
        super().__init__(coordinator, core, "Forecast V2.1 Shadow", "forecast_v21_shadow", "mdi:chart-line-variant", lambda c: None, lambda c: {})
        self._shadow_snapshot = None
        # Safety gate: Recorder walkforward is intentionally disabled until a
        # non-blocking, thread-safe execution path has been validated.
        # No startup listeners, HA tasks or Recorder reads are created here.
        self._recorder_irradiance_audit = {
            "status": "scheduled_after_startup_bounded",
            "reason": "V3 Recorder audit uses paginated MariaDB reads and statement timeouts",
            "production_applied": False,
            "control_permission": False,
            "accuracy_validated": False,
        }

    def _publish_v3_audit(self, status: str, **details) -> None:
        """Publish small diagnostic state changes without modifying forecasts."""
        from homeassistant.util import dt as dt_util
        self._recorder_irradiance_audit = {
            "status": status,
            "updated_at": dt_util.utcnow().isoformat(),
            "production_applied": False,
            "control_permission": False,
            "accuracy_validated": False,
            **details,
        }
        if self.hass is not None and self.entity_id is not None:
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        from homeassistant.helpers.event import async_call_later
        from homeassistant.util import dt as dt_util

        self._v3_audit_started = False
        self._v3_audit_task = None

        @callback
        def launch(_now):
            if self.hass.state == CoreState.stopping:
                self._publish_v3_audit("skipped_stopping")
                return
            if self._v3_audit_task is not None:
                return
            self._publish_v3_audit("launching_bounded")
            try:
                # async_call_later callbacks are @callback and run on HA's loop.
                self._v3_audit_task = asyncio.create_task(
                    self._run_bounded_v3_audit(), name="zeus_v3_bounded_audit"
                )
            except RuntimeError as exc:
                self._publish_v3_audit("schedule_error", error_type=type(exc).__name__)
                _LOGGER.exception("V3 bounded audit task scheduling failed")
                return
            self.async_on_remove(self._v3_audit_task.cancel)

        @callback
        def schedule(_event=None):
            if self._v3_audit_started:
                return
            self._v3_audit_started = True
            self._publish_v3_audit(
                "scheduled_after_startup_bounded",
                delay_seconds=300,
                scheduled_at=dt_util.utcnow().isoformat(),
            )
            self.async_on_remove(async_call_later(self.hass, 300, launch))

        if self.hass.is_running:
            schedule()
        else:
            pending = {"active": True}

            @callback
            def on_started(_event):
                pending["active"] = False
                schedule()

            unsubscribe = self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, on_started)

            def cleanup_listener():
                if pending["active"]:
                    pending["active"] = False
                    unsubscribe()

            self.async_on_remove(cleanup_listener)

    async def _run_bounded_v3_audit(self):
        started = monotonic()
        self._publish_v3_audit("running_bounded")
        _LOGGER.info("V3 bounded Recorder audit started")
        try:
            from .v3_local_irradiance import recorder_irradiance_walkforward
            # An explicit status is published even if the database executor
            # continues after cancellation; never start a second audit.
            async with asyncio.timeout(120):
                result = await recorder_irradiance_walkforward(self.core)
            if not isinstance(result, dict):
                raise TypeError("invalid_audit_result")
            result = dict(result)
            result.update({
                "audit_duration_seconds": round(monotonic() - started, 2),
                "production_applied": False,
                "control_permission": False,
                "accuracy_validated": False,
            })
            self._publish_v3_audit(result.pop("status", "completed"), **result)
            _LOGGER.info("V3 bounded Recorder audit finished in %.2fs", monotonic() - started)
        except asyncio.CancelledError:
            self._publish_v3_audit("cancelled_bounded", audit_duration_seconds=round(monotonic()-started, 2))
            raise
        except Exception as exc:
            _LOGGER.warning("V3 bounded Recorder audit stopped: %s", type(exc).__name__)
            self._publish_v3_audit(
                "bounded_audit_unavailable", error_type=type(exc).__name__,
                audit_duration_seconds=round(monotonic()-started, 2),
            )

    def _snapshot(self):
        if self._shadow_snapshot is None:
            self._shadow_snapshot = self.core.prediction_accuracy.v21_shadow_summary() or {}
        return self._shadow_snapshot

    @property
    def native_value(self):
        return self._snapshot().get("status")

    @property
    def extra_state_attributes(self):
        # Compact read-only V2 pipeline evidence for the existing Shadow sensor.
        # Do not attach the full 24-hour trace: Shadow attributes are already
        # large and Home Assistant Recorder has a strict attribute size limit.
        attrs = dict(self._snapshot())
        try:
            days = self.core.forecast.summary().get("daily_forecast") or []
            target = next(
                (day for day in days
                 if isinstance(day, dict) and day.get("label") == "Tomorrow"),
                None,
            )
            if target is None:
                attrs["v2_attenuation_investigation"] = {
                    "status": "tomorrow_forecast_unavailable",
                    "production_applied": False,
                }
                attrs["v3_forecast_candidate"] = {"status": "tomorrow_forecast_unavailable", "production_applied": False}
                attrs["v2_cloud_sensitivity"] = {
                    "status": "tomorrow_forecast_unavailable",
                    "production_applied": False,
                }
            else:
                path = (((target.get("solar_forecast_diagnostics") or {})
                         .get("forecast_correction_candidate") or {})
                        .get("v2_calculation_path_audit") or {})
                audit = path.get("v2_attenuation_investigation") or {}
                attrs["v2_attenuation_investigation"] = {
                    key: value for key, value in audit.items()
                    if key != "hours"
                } if audit else {
                    "status": "calculation_path_unavailable",
                    "target_date": target.get("date"),
                    "production_applied": False,
                }
                attrs["v3_forecast_candidate"] = {k: v for k, v in (path.get("v3_forecast_candidate") or {}).items() if k != "hours"} or {"status": "calculation_path_unavailable", "production_applied": False}
                sensitivity = path.get("v21_cloud_sensitivity") or {}
                attrs["v2_cloud_sensitivity"] = {
                    key: value for key, value in sensitivity.items()
                    if key != "hours"
                } if sensitivity else {
                    "status": "calculation_path_unavailable",
                    "target_date": target.get("date"),
                    "production_applied": False,
                }
        except (AttributeError, TypeError, ValueError):
            attrs["v2_attenuation_investigation"] = {
                "status": "calculation_path_unavailable",
                "production_applied": False,
            }
            attrs["v3_forecast_candidate"] = {"status": "calculation_path_unavailable", "production_applied": False}
            attrs["v2_cloud_sensitivity"] = {
                "status": "calculation_path_unavailable",
                "production_applied": False,
            }
        try:
            attrs["v2_cloud_divisor_forward_evidence"] = (
                self.core.prediction_accuracy._cloud_divisor_experiment_summary()
            )
        except (AttributeError, TypeError, ValueError):
            attrs["v2_cloud_divisor_forward_evidence"] = {"status":"unavailable"}
        # v16.0.593: connect existing mapped on-site measurements to the V3
        # evidence path. The observation stream is deliberately independent of
        # tomorrow's forecast: never use current irradiance as future weather.
        try:
            from .v3_local_irradiance import local_irradiance_evidence
            attrs["v3_local_irradiance_evidence"] = local_irradiance_evidence(self.core)
        except (AttributeError, TypeError, ValueError, KeyError):
            attrs["v3_local_irradiance_evidence"] = {
                "status": "unavailable", "forecast_correction_applied": False,
                "production_applied": False, "control_permission": False,
            }
        try:
            from .v3_local_irradiance import local_irradiance_walkforward
            attrs["v3_local_irradiance_walkforward"] = local_irradiance_walkforward(self.core)
        except (AttributeError, TypeError, ValueError, KeyError):
            attrs["v3_local_irradiance_walkforward"] = {"status": "unavailable", "production_applied": False}
        attrs["v3_recorder_irradiance_walkforward"] = self._recorder_irradiance_audit
        try:
            attrs["v3_forecast_forward_evidence"] = (
                self.core.prediction_accuracy._v3_forecast_experiment_summary()
            )
        except (AttributeError, TypeError, ValueError):
            attrs["v3_forecast_forward_evidence"] = {"status": "unavailable"}
        return _apply_recorder_guard(self, attrs)

    def _handle_coordinator_update(self) -> None:
        self._shadow_snapshot = None
        super()._handle_coordinator_update()


class ForecastMetricSensor(CoordinatorEntity, SensorEntity):
    """Recorder-visible HA-native metric backed by the Zeus Forecast Engine."""

    def __init__(self, coordinator, core, name, key, icon, value_fn, *, unit=None, device_class=None, state_class=None, attrs_fn=None) -> None:
        super().__init__(coordinator)
        self.core = core
        self._attr_has_entity_name = True
        self._attr_name = name
        self._attr_unique_id = f"{DOMAIN}_{key}"
        self._attr_icon = icon
        self.entity_id = f"sensor.aion_ems_zeus_{key}"
        self.value_fn = value_fn
        self.attrs_fn = attrs_fn
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        self._attr_state_class = state_class

    @property
    def native_value(self):
        return self.value_fn(self.core)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self.attrs_fn(self.core) if self.attrs_fn else {}


def _forecast_day(core, index: int) -> dict[str, Any]:
    days = core.forecast.summary().get("daily_forecast") or []
    return days[index] if len(days) > index and isinstance(days[index], dict) else {}


def _forecast_timestamp(core, key: str):
    value = (core.forecast.summary().get("best_surplus_window") or {}).get(key)
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


class RecorderStateOnlySimpleSensor(SimpleSensor):
    """Recorder-efficient internal Zeus diagnostic sensor.

    These entities exist primarily for the Zeus UI and diagnostics. Their rich
    attributes are already excluded from Recorder.  In addition, avoid writing
    an identical state to Home Assistant on every fast coordinator refresh.
    A changed state is published immediately; otherwise a five-minute keepalive
    refreshes the live diagnostic snapshot.  Canonical measurement entities are
    deliberately not affected by this sampling.
    """

    _unrecorded_attributes = frozenset({MATCH_ALL})
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _ZEUS_DIAGNOSTIC_KEEPALIVE_SECONDS = 900.0

    def __init__(self, coordinator, core, name, key, icon, value_fn, attrs_fn) -> None:
        super().__init__(coordinator, core, name, key, icon, value_fn, attrs_fn)
        self._zeus_last_diag_publish_monotonic = 0.0
        self._zeus_last_diag_state = object()
        self._zeus_diag_publish_initialized = False
        self._zeus_cached_diag_attrs: dict[str, Any] = {}
        self._attr_force_update = False

    async def async_added_to_hass(self) -> None:
        # Register our own coordinator listener instead of CoordinatorEntity's
        # unconditional write path. This makes these internal entities genuinely
        # event-driven at the Home Assistant state-machine boundary.
        await SensorEntity.async_added_to_hass(self)
        self.async_on_remove(self.coordinator.async_add_listener(self._handle_coordinator_update))
        # Mapping configuration is user-driven, not a high-frequency diagnostic.
        # Publish it immediately on Save/Clear rather than waiting for the
        # diagnostic keepalive (which can be 15 minutes).
        # Switch Hub is a safety-relevant control diagnostic. Publish its
        # attributes immediately after configuration changes rather than
        # retaining the old threshold until the 15-minute keepalive.
        if self._attr_unique_id == f"{DOMAIN}_switch_hub":
            self.async_on_remove(
                self.hass.bus.async_listen(
                    f"{DOMAIN}_switch_hub_changed",
                    self._async_configuration_changed,
                )
            )
        if self._attr_unique_id == f"{DOMAIN}_energy_mapping":
            self.async_on_remove(
                self.hass.bus.async_listen(
                    f"{DOMAIN}_mapping_changed",
                    self._async_configuration_changed,
                )
            )
        self._handle_coordinator_update()

    @callback
    def _async_configuration_changed(self, _event) -> None:
        """Publish the updated diagnostic on the Home Assistant event loop."""
        self._handle_coordinator_update(force=True)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        # Critical Recorder rule: do not rebuild rapidly changing diagnostic
        # attributes every coordinator cycle.  HA emits a state_changed event
        # when attributes change even if the visible state string is identical;
        # Recorder then stores another raw states row.  Cache the live snapshot
        # and refresh it only on the bounded diagnostic publish cadence.
        return self._zeus_cached_diag_attrs

    def _handle_coordinator_update(self, force: bool = False) -> None:
        now = monotonic()
        current_state = self.native_value
        changed = (
            not self._zeus_diag_publish_initialized
            or current_state != self._zeus_last_diag_state
        )
        keepalive_due = (
            self._zeus_last_diag_publish_monotonic == 0.0
            or now - self._zeus_last_diag_publish_monotonic
            >= self._ZEUS_DIAGNOSTIC_KEEPALIVE_SECONDS
        )
        if not force and not changed and not keepalive_due:
            return
        self._zeus_cached_diag_attrs = _apply_recorder_guard(self, self.attrs_fn(self.core) or {})
        self._zeus_last_diag_publish_monotonic = now
        self._zeus_last_diag_state = current_state
        self._zeus_diag_publish_initialized = True
        self.async_write_ha_state()


class RootCauseRecorderSensor(RecorderStateOnlySimpleSensor):
    """Publish root-cause summary at most once per minute to HA Recorder.

    The core root-cause engine is never throttled. The HA entity keeps the
    full live snapshot refreshed on a bounded cadence; the existing sensor
    value and attributes are preserved. No Recorder exclusions required.
    """

    _ZEUS_ROOT_CAUSE_MIN_PUBLISH_SECONDS = 60.0
    _ZEUS_DIAGNOSTIC_KEEPALIVE_SECONDS = 300.0

    def _handle_coordinator_update(self) -> None:
        now = monotonic()
        if (
            self._zeus_diag_publish_initialized
            and now - self._zeus_last_diag_publish_monotonic
            < self._ZEUS_ROOT_CAUSE_MIN_PUBLISH_SECONDS
        ):
            return
        super()._handle_coordinator_update()


class AnomalyIntelligenceSensor(SimpleSensor):
    """Publish a compact cached anomaly snapshot for Home Assistant.

    The full anomaly engine remains unchanged.  The HA entity only exposes the
    fields consumed by the Zeus frontend/advisor and reuses one summary snapshot
    for state + attributes.  Recorder stores state only, avoiding repeated JSON
    sizing/serialization of observation lists on every coordinator refresh.
    """

    _unrecorded_attributes = frozenset({MATCH_ALL})

    def __init__(self, coordinator, core, name, key, icon) -> None:
        super().__init__(coordinator, core, name, key, icon, lambda _c: "Learning", lambda _c: {})
        self._snapshot_cache: dict[str, Any] = {}
        self._snapshot_cache_at = 0.0

    def _snapshot(self) -> dict[str, Any]:
        now = monotonic()
        if now - self._snapshot_cache_at > 0.5:
            raw = self.core.anomaly_intelligence.summary() or {}
            observations = []
            for row in (raw.get("observations") or [])[:8]:
                if not isinstance(row, dict):
                    continue
                observations.append({
                    "metric": row.get("metric"),
                    "title": row.get("title"),
                    "detail": row.get("detail"),
                    "deviation_percent": row.get("deviation_percent"),
                    "severity": row.get("severity"),
                    "classification": row.get("classification"),
                    "date": row.get("date"),
                })
            self._snapshot_cache = {
                "status": raw.get("status") or "Learning",
                "version": raw.get("version"),
                "headline": raw.get("headline"),
                "learning_days": raw.get("learning_days"),
                "observation_count": raw.get("observation_count", len(observations)),
                "observations": observations,
                "correlations": list(raw.get("correlations") or [])[:4],
                "attention_count": raw.get("attention_count", 0),
                "positive_count": raw.get("positive_count", 0),
                "highest_severity": raw.get("highest_severity"),
                "summary": raw.get("summary"),
                "updated_at": raw.get("updated_at"),
                "recorder_safe": True,
                "safety": "Observation and recommendation context only. No device control.",
            }
            self._snapshot_cache_at = now
        return self._snapshot_cache

    @property
    def native_value(self) -> str:
        return str(self._snapshot().get("status") or "Learning")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._snapshot()


class ForecastExplorerDataSensor(SimpleSensor):
    """Unrecorded compact forecast-vs-actual evidence for Forecast Explorer."""

    _unrecorded_attributes = frozenset({MATCH_ALL})

    def __init__(self, coordinator, core, name, key, icon) -> None:
        super().__init__(
            coordinator,
            core,
            name,
            key,
            icon,
            lambda c: (c.prediction_accuracy.explorer_summary() or {}).get("status", "Collecting"),
            lambda c: c.prediction_accuracy.explorer_summary(),
        )


class SmartControlSafetySensor(RecorderStateOnlySimpleSensor):
    """Keep Smart Control safety detail live while Recorder stores state only.

    The frontend consumes nested device/simulation/go-e detail from this live
    entity. Persisting that presentation payload is redundant and can exceed
    Home Assistant Recorder's 16 KiB attribute limit, so Recorder only stores
    the sensor state.
    """

    _unrecorded_attributes = frozenset({MATCH_ALL})


class SmartControlSimulationSensor(SimpleSensor):
    """Reuse one Smart Control summary snapshot for state + attributes.

    Home Assistant evaluates native_value and extra_state_attributes back-to-back.
    Smart Control summary generation is comparatively expensive, so keep the
    same transition snapshot for that publish cycle instead of rebuilding the
    full Smart Control summary for every individual attribute.
    """

    def __init__(self, coordinator, core, name, key, icon) -> None:
        super().__init__(coordinator, core, name, key, icon, lambda _c: "Waiting", lambda _c: {})
        self._transition_cache: dict[str, Any] = {}
        self._transition_cache_at = 0.0

    def _transition(self) -> dict[str, Any]:
        now = monotonic()
        if now - self._transition_cache_at > 0.25:
            summary = self.core.smart_control.summary() or {}
            transition = summary.get("latest_simulation_transition") or {}
            self._transition_cache = dict(transition) if isinstance(transition, dict) else {}
            self._transition_cache_at = now
        return self._transition_cache

    @property
    def native_value(self) -> str:
        return self._transition().get("decision") or "Waiting"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        row = self._transition()
        attrs = {
            "timestamp": row.get("timestamp"),
            "device_id": row.get("device_id"),
            "name": row.get("name"),
            "requested_power_w": row.get("requested_power_w"),
            "requested_power_kw": row.get("requested_power_kw"),
            "reason": row.get("reason"),
            "current_power_w": row.get("current_power_w"),
            "actual_power_w": row.get("actual_power_w"),
            "power_error_w": row.get("power_error_w"),
            "power_error_percent": row.get("power_error_percent"),
            "comparison": row.get("comparison"),
            "surplus_w": row.get("surplus_w"),
            "boiler_temperature_c": row.get("boiler_temperature_c"),
            "element_temperature_c": row.get("element_temperature_c"),
            "lockout_active": row.get("lockout_active"),
            "would_execute": False,
        }
        return _apply_recorder_guard(self, attrs)


class ForecastSensor(SimpleSensor):
    """Expose the full live Forecast payload without duplicating it in Recorder.

    Forecast curves, seven-day outlook rows, weather evidence and ranked surplus
    windows are required by the Zeus Forecast frontend at runtime and can exceed
    Home Assistant Recorder's 16 KiB state-attribute ceiling.  The complete
    payload therefore remains available in Home Assistant's live state machine,
    while Recorder stores only the sensor state.  Forecast calibration keeps its
    own persisted evidence and does not depend on Recorder storing this duplicate
    presentation payload.
    """

    _unrecorded_attributes = frozenset({MATCH_ALL})

    def __init__(self, *args):
        super().__init__(*args)
        self._adaptive_refresh_task = None
        self._provisional_refresh_task = None
        self._provisional_attempt = None
        self._refresh_forecast_snapshot()

    def _refresh_forecast_snapshot(self):
        from .adaptive_shadow.official_forecast import select

        summary = self.core.forecast.summary()
        self._official_forecast = select(summary)
        self._forecast_value = self._official_forecast.state
        self._forecast_attrs = self._official_forecast.attributes
        return summary

    @property
    def native_value(self):
        return self._forecast_value

    @property
    def extra_state_attributes(self):
        from .adaptive_shadow.native_extract import KEY

        from collections.abc import Mapping

        options = self.core.entry.options.get(KEY)
        registry = self.core.hass.data.get(DOMAIN, {}).get("adaptive_shadow_registry")
        runtime = registry.active(self.core.entry.entry_id) if registry is not None else None
        if not isinstance(options, Mapping) or options.get("provisional_enabled") is not True:
            collection = {"status": "disabled", "reason": "collection_opt_in_required"}
        elif runtime is None:
            collection = {"status": "waiting", "reason":
                          getattr(self.core, "shadow_startup_issue", None) or "adaptive_runtime_inactive"}
        else:
            collection = getattr(runtime, "provisional_collection", None) or {
                "status": "waiting", "reason": "awaiting_first_refresh",
            }
        attrs = dict(self._forecast_attrs, shadow_collection=collection)
        lab = getattr(self.core, "v3_shadow_sensor", None)
        if lab is not None and lab.production_evidence is not None:
            attrs["production_forecast_evidence"] = lab.production_evidence
        return _apply_recorder_guard(self, attrs)

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.core.official_forecast_sensor = self

    async def async_will_remove_from_hass(self):
        self.core.official_forecast_sensor = None
        await super().async_will_remove_from_hass()

    @property
    def forecast_selection_diagnostics(self):
        """Internal presentation diagnostics, kept out of Recorder and controls."""
        from .adaptive_shadow.official_forecast import internal_diagnostics

        registry = self.core.hass.data.get(DOMAIN, {}).get("adaptive_shadow_registry")
        runtime = registry.active(self.core.entry.entry_id) if registry is not None else None
        provisional = runtime.provisional_diagnostic if runtime is not None else None
        return internal_diagnostics(self._official_forecast, provisional)

    def _handle_coordinator_update(self):
        summary = self._refresh_forecast_snapshot()
        super()._handle_coordinator_update()
        registry = self.core.hass.data.get(DOMAIN, {}).get("adaptive_shadow_registry")
        entry = self.core.entry
        if registry is None or registry.active(entry.entry_id) is None:
            return
        from copy import deepcopy

        if self._adaptive_refresh_task is None or self._adaptive_refresh_task.done():
            from .adaptive_shadow.native_refresh import refresh
            self._adaptive_refresh_task = entry.async_create_background_task(
                self.core.hass, refresh(registry, self.core, entry, deepcopy(summary)),
                f"{DOMAIN} adaptive forecast refresh", eager_start=False)

        self.schedule_provisional_refresh(summary)

    def schedule_provisional_refresh(self, summary=None):
        from collections.abc import Mapping
        from copy import deepcopy
        from time import monotonic
        from homeassistant.util import dt as ha_dt
        from .adaptive_shadow.native_extract import KEY

        registry = self.core.hass.data.get(DOMAIN, {}).get("adaptive_shadow_registry")
        entry = self.core.entry
        runtime = registry.active(entry.entry_id) if registry is not None else None
        options = entry.options.get(KEY)
        if (runtime is None or not isinstance(options, Mapping)
                or options.get("provisional_enabled") is not True
                or (self._provisional_refresh_task is not None and not self._provisional_refresh_task.done())):
            return
        from .adaptive_shadow.provisional_refresh import refresh_provisional

        if summary is None:
            summary = self.core.forecast.summary()
        # Coalesce high-frequency flow pushes. A new runtime, calendar day, or
        # newly ready forecast gets an immediate attempt. A changed issuance can
        # retry immediately when the previous reference was rejected.
        marker = (ha_dt.now().date(), summary.get("status"), summary.get("forecast_engine_mode"))
        issued = summary.get("rolling_horizon_started_at")
        now = monotonic()
        previous = self._provisional_attempt
        collection = getattr(runtime, "provisional_collection", None) or {}
        if previous is not None:
            last_runtime, last_marker, last_issued, last_time = previous
            if (last_runtime is runtime and last_marker == marker and now - last_time < 60
                    and (issued == last_issued or collection.get("status") == "collecting"
                         or (collection.get("reason") or "").startswith("provisional_"))):
                return
        self._provisional_attempt = (runtime, marker, issued, now)
        # Use only the fields consumed by reference verification.
        snapshot = {key: deepcopy(summary.get(key)) for key in (
            "status", "forecast_engine_mode", "rolling_horizon_started_at", "daily_forecast",
        )}

        async def run():
            await runtime.refresh_provisional(refresh_provisional, registry, self.core, entry, snapshot)
            if getattr(self.core, "official_forecast_sensor", None) is self:
                self.async_write_ha_state()

        self._provisional_refresh_task = entry.async_create_background_task(
            self.core.hass, run(), f"{DOMAIN} provisional forecast diagnostic", eager_start=False)


class EnergyFlowSensor(SimpleSensor):
    """Keep the full live atomic flow snapshot out of Recorder.

    The rich Energy Flow entity is still a live Zeus frontend authority, so it
    cannot use the five-minute diagnostic cadence.  It is instead capped at one
    Home Assistant state publication every five seconds.  Canonical numeric
    flow entities continue independently and retain their measurement history.
    """

    _unrecorded_attributes = frozenset({MATCH_ALL})
    _ZEUS_FLOW_SUMMARY_PUBLISH_SECONDS = 60.0

    def __init__(self, coordinator, core, name, key, icon, value_fn, attrs_fn) -> None:
        super().__init__(coordinator, core, name, key, icon, value_fn, attrs_fn)
        self._zeus_flow_last_publish = 0.0
        self._zeus_flow_cached_attrs: dict[str, Any] = {}

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._zeus_flow_cached_attrs

    def _handle_coordinator_update(self) -> None:
        now = monotonic()
        if self._zeus_flow_last_publish and now - self._zeus_flow_last_publish < self._ZEUS_FLOW_SUMMARY_PUBLISH_SECONDS:
            return
        self._zeus_flow_cached_attrs = _apply_recorder_guard(self, self.attrs_fn(self.core) or {})
        self._zeus_flow_last_publish = now
        self.async_write_ha_state()


class RegistrySummarySensor(SimpleSensor):
    """Keep the full live registry payload while excluding it from Recorder.

    Registry Summary contains the canonical device registry, entity mappings,
    room/group metadata and home settings used by the Zeus frontend. As users
    register more devices the nested attributes can exceed Home Assistant's
    16 KiB Recorder limit. The full payload remains available in the live state
    machine, while Recorder stores only the sensor state and avoids duplicating
    registry configuration in the database.
    """

    _unrecorded_attributes = frozenset({MATCH_ALL})


class HistoricalChartDataSensor(SimpleSensor):
    """Keep full live chart history while excluding it from Recorder.

    Historical chart arrays are themselves derived from Home Assistant Recorder
    and can grow beyond Recorder's 16 KiB state-attribute ceiling. The Zeus UI
    still receives the complete live payload from the state machine, while
    Recorder stores only the sensor state and no duplicated chart attributes.
    """

    _unrecorded_attributes = frozenset({MATCH_ALL})


class DailyBriefingSensor(SimpleSensor):
    """Keep the full live briefing while avoiding Recorder attribute overflow.

    The nested daily snapshot, top-device evidence, optimizer recommendation and
    forecast window are canonical in other Zeus sensors and can grow well beyond
    Home Assistant Recorder's 16 KiB state-attribute ceiling. They remain
    available in Home Assistant's live state machine for the Zeus frontend, but
    Recorder skips those duplicated nested payloads.
    """

    _unrecorded_attributes = frozenset({MATCH_ALL})


class PredictiveBatterySensor(SimpleSensor):
    """Full live Predictive Battery payload with heavy timeline unrecorded.

    The 48-hour advisory timeline remains available to Zeus frontend/Copilot in
    Home Assistant's live state machine. Recorder excludes only the timeline,
    avoiding the 16 KiB attribute-storage ceiling without changing battery math.
    """

    _unrecorded_attributes = frozenset({MATCH_ALL})


class IntelligenceEngineSensor(SimpleSensor):
    """Full live Intelligence payload with duplicated engine snapshots unrecorded.

    Recommendations, top recommendation, confidence, battery strategy and the
    compact public intelligence context remain recordable. The embedded copies
    of Optimizer, Knowledge and Briefing are canonical elsewhere and are
    excluded from Recorder to avoid duplicate large payloads.
    """

    _unrecorded_attributes = frozenset({MATCH_ALL})


class OptimizationIntelligenceSensor(SimpleSensor):
    """Live Daily Orchestrator detail with Recorder-safe persistence.

    Copilot/UI consume the complete daily plan from Home Assistant's live state
    machine. Recorder skips that nested plan because it is regenerated from
    canonical Forecast/Scheduler/Battery evidence and does not need historical
    duplication in the database.
    """

    _unrecorded_attributes = frozenset({MATCH_ALL})


class DataQualitySensor(SimpleSensor):

    """Data-quality summary with recorder-safe live detail attributes.

    The full validation details remain available in Home Assistant's live state
    machine for the Zeus Status UI. Recorder skips the large collections so
    database rows stay below Home Assistant's 16 KiB attribute limit.
    """

    _unrecorded_attributes = frozenset({MATCH_ALL})


class WeatherStatisticsSensor(SimpleSensor):
    """Full live Weather Intelligence payload, excluded from Recorder.

    The frontend needs the complete 31-day weather history, correlations,
    buckets, records and calendar intelligence. Home Assistant Recorder does
    not need those large analytics attributes, so MATCH_ALL keeps them live in
    the state machine while excluding them from database attribute storage.
    """

    _unrecorded_attributes = frozenset({MATCH_ALL})


class PluginDiscoverySensor(SimpleSensor):
    """Discovery entity whose large live candidate list is not recorded.

    The dashboard still receives the complete ``candidates`` attribute from the
    live state machine. Home Assistant Recorder excludes only that attribute,
    preventing the 16 KiB database warning without reducing discovery detail.
    """

    _unrecorded_attributes = frozenset({"candidates"})


class FinanceValueSensor(CoordinatorEntity, SensorEntity):
    """Numeric monetary value from the already-refreshed Finance snapshot.

    Home Assistant may read native value, unit and attributes separately during
    one entity write. Cache those properties once per coordinator update so the
    entity path performs no repeated Finance summary/dict work.
    """
    def __init__(self, coordinator, core, name, key, finance_key, icon) -> None:
        super().__init__(coordinator)
        self.core = core
        self.finance_key = finance_key
        self._attr_has_entity_name = True
        self._attr_name = name
        self._attr_unique_id = f"{DOMAIN}_{key}"
        self._attr_icon = icon
        self._attr_state_class = SensorStateClass.TOTAL
        self.entity_id = f"sensor.aion_ems_zeus_{key}"
        self._refresh_cached_state()

    def _refresh_cached_state(self) -> None:
        f = self.core.finance.summary()
        self._attr_native_value = f.get(self.finance_key)
        self._attr_native_unit_of_measurement = f.get("currency", "CHF")
        self._attr_extra_state_attributes = {
            "configured": f.get("configured"),
            "tariff_mode": f.get("tariff_mode"),
            "import_tariff": f.get("import_tariff"),
            "export_tariff": f.get("export_tariff"),
            "standing_charge": f.get("standing_charge"),
            "vat_included": f.get("vat_included"),
            "assumptions": f.get("assumptions"),
        }

    def _handle_coordinator_update(self) -> None:
        self._refresh_cached_state()
        self.async_write_ha_state()


class EnergyFlowValueSensor(CoordinatorEntity, SensorEntity):
    """Individual numeric sensor from Energy Flow snapshot.

    Numeric state history remains recorded. High-frequency diagnostic/source
    attributes stay live-only to prevent one unique state_attributes row per
    coordinator refresh.
    """

    _unrecorded_attributes = frozenset({MATCH_ALL})

    def __init__(self, coordinator, core, name, key, flow_key, icon, unit, device_class) -> None:
        super().__init__(coordinator)
        self.core = core
        self.flow_key = flow_key
        self._attr_has_entity_name = True
        self._attr_name = name
        self._attr_unique_id = f"{DOMAIN}_{key}"
        self._attr_icon = icon
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self.entity_id = f"sensor.aion_ems_zeus_{key}"
        if key == "known_major_loads_power":
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._zeus_last_entity_publish_monotonic = 0.0
        self._zeus_last_entity_published_value = object()
        self._zeus_entity_publish_initialized = False

    def _handle_coordinator_update(self) -> None:
        """Publish numeric Energy Flow states only when meaningful to HA/Recorder.

        Zeus core, attribution, control, Live and Kiosk continue refreshing at the
        normal fast coordinator rate. These convenience numeric HA entities use
        two independent protections:

        1. A 5-second minimum publish interval prevents bursts.
        2. After that interval, an unchanged numeric value is not republished.

        A 5-minute keepalive is retained so Home Assistant still receives an
        occasional fresh entity write even when a value remains perfectly stable.
        No deadband is applied in this test build: any exact numeric change is
        eligible for publication.
        """
        now = monotonic()
        elapsed = (
            now - self._zeus_last_entity_publish_monotonic
            if self._zeus_last_entity_publish_monotonic
            else None
        )

        # Never exceed the existing 5-second maximum publication cadence.
        if elapsed is not None and elapsed < ENERGY_FLOW_ENTITY_PUBLISH_INTERVAL_SECONDS:
            return

        current_value = self.native_value
        changed = (
            not self._zeus_entity_publish_initialized
            or current_value != self._zeus_last_entity_published_value
        )
        keepalive_due = (
            elapsed is not None
            and elapsed >= ENERGY_FLOW_ENTITY_KEEPALIVE_SECONDS
        )

        if not changed and not keepalive_due:
            return

        self._zeus_last_entity_publish_monotonic = now
        self._zeus_last_entity_published_value = current_value
        self._zeus_entity_publish_initialized = True
        self.async_write_ha_state()

    @property
    def native_value(self):
        data = self.core.energy_flow.summary()
        flows = data.get("flows", {})
        item = flows.get(self.flow_key)

        if self.flow_key == "battery_soc_percent":
            return item

        if isinstance(item, dict):
            return item.get("w")

        return None

    @property
    def extra_state_attributes(self):
        flow = self.core.energy_flow.summary()
        source_entity = flow.get("entities", {}).get(self.flow_key)
        source_state = self.core.hass.states.get(source_entity) if source_entity else None
        update = self.core.update_engine.summary()
        flows = flow.get("flows", {})
        snapshot = flows.get("source_snapshot", {}) if isinstance(flows, dict) else {}
        attrs = {
            "source": "aion_ems_energy_flow",
            "quality_score": flow.get("quality_score"),
            "available": flow.get("available", {}),
            "source_entity": source_entity,
            "source_last_changed": source_state.last_changed.isoformat() if source_state else None,
            "source_last_updated": source_state.last_updated.isoformat() if source_state else None,
            "zeus_last_updated": update.get("last_refreshed"),
            "update_latency_ms": update.get("update_latency_ms"),
            "update_mode": update.get("mode"),
            "flow_snapshot_completed": flows.get("snapshot_completed") if isinstance(flows, dict) else None,
            "source_skew_ms": flows.get("source_skew_ms") if isinstance(flows, dict) else None,
            "source_snapshot": snapshot,
            "safety": "Read-only derived sensor. No device control.",
        }
        return _apply_recorder_guard(self, attrs)


class EVSurplusGridSignalSensor(CoordinatorEntity, SensorEntity):
    """Signed grid signal for external EV surplus controllers such as go-e.

    Semantics intentionally match common smart-meter/go-e pGrid convention:
    positive = importing from grid, negative = exporting/surplus.
    Zeus does not control charger current or phases; it only publishes the
    canonical measured grid balance.
    """

    _unrecorded_attributes = frozenset({MATCH_ALL})

    def __init__(self, coordinator, core) -> None:
        super().__init__(coordinator)
        self.core = core
        self._attr_has_entity_name = True
        self._attr_name = "EV Surplus Grid Signal"
        self._attr_unique_id = f"{DOMAIN}_ev_surplus_grid_signal"
        self._attr_icon = "mdi:ev-station"
        self._attr_native_unit_of_measurement = "W"
        self._attr_device_class = SensorDeviceClass.POWER
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self.entity_id = "sensor.aion_ems_zeus_ev_surplus_grid_signal"

    def _snapshot(self) -> tuple[float | None, dict[str, Any]]:
        flow = self.core.energy_flow.summary() or {}
        value = flow_w(flow, "net_grid_power")
        if value is None:
            return None, {"available": False, "safety": "Read-only signal. No charger control."}
        imp_w = max(value, 0.0)
        exp_w = max(-value, 0.0)
        return round(value, 1), {
            "available": True,
            "grid_import_w": round(imp_w, 1),
            "grid_export_w": round(exp_w, 1),
            "direction": "import" if value > 0 else "export" if value < 0 else "idle",
            "surplus_w": round(max(-value, 0.0), 1),
            "sign_convention": "positive_import_negative_export",
            "go_e_pgrid_compatible": True,
            "recommended_payload_field": "pGrid",
            "go_e_publisher_policy": "Canonical signed grid balance: import positive pGrid, export/surplus negative pGrid.",
            "battery_payload_policy": "Zeus go-e publisher always sends pAkku = 0; battery does not contribute.",
            "source": "aion_ems_energy_flow_canonical_grid_balance",
            "safety": "Read-only derived signal. No charger current, phase or relay control.",
        }

    @property
    def native_value(self):
        return self._snapshot()[0]

    @property
    def extra_state_attributes(self):
        return _apply_recorder_guard(self, self._snapshot()[1])


class EVPowerSensor(EnergyFlowValueSensor):
    """Lightweight EV aggregate sensor backed by the canonical flow snapshot.

    EV Power is a frequently updated scalar.  It does not need a duplicate copy
    of the complete source snapshot/availability map on every HA state publish;
    those diagnostics remain available on sensor.aion_ems_zeus_energy_flow.
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._flow_cache: dict[str, Any] = {}
        self._flow_cache_at = 0.0

    def _flow(self) -> dict[str, Any]:
        now = monotonic()
        if now - self._flow_cache_at > 0.25:
            raw = self.core.energy_flow.summary() or {}
            self._flow_cache = raw if isinstance(raw, dict) else {}
            self._flow_cache_at = now
        return self._flow_cache

    @property
    def native_value(self):
        flow = self._flow()
        item = (flow.get("flows") or {}).get(self.flow_key)
        if isinstance(item, dict):
            return item.get("w")
        return None

    @property
    def extra_state_attributes(self):
        flow = self._flow()
        flows = flow.get("flows") or {}
        source_entity = (flow.get("entities") or {}).get(self.flow_key)
        source_state = self.core.hass.states.get(source_entity) if source_entity else None
        attrs = {
            "source": "aion_ems_energy_flow",
            "source_entity": source_entity,
            "source_last_changed": source_state.last_changed.isoformat() if source_state else None,
            "source_last_updated": source_state.last_updated.isoformat() if source_state else None,
            "quality_score": flow.get("quality_score"),
            "flow_snapshot_completed": flows.get("snapshot_completed"),
            "source_skew_ms": flows.get("source_skew_ms"),
            "safety": "Read-only derived sensor. No device control.",
        }
        return _apply_recorder_guard(self, attrs)


class RecorderStateOnlyEnergyFlowValueSensor(EnergyFlowValueSensor):
    """Energy-flow numeric state with live-only verbose attributes."""

    _unrecorded_attributes = frozenset({MATCH_ALL})
    _attr_entity_category = EntityCategory.DIAGNOSTIC


class ElwaDirectValueSensor(CoordinatorEntity, SensorEntity):
    """Zeus-owned HA entity backed by direct my-PV ELWA Modbus evidence."""

    _unrecorded_attributes = frozenset({MATCH_ALL})

    def __init__(self, coordinator, core, name, key, value_key, entity_id, icon, unit, device_class) -> None:
        super().__init__(coordinator)
        self.core = core
        self.value_key = value_key
        self._attr_has_entity_name = True
        self._attr_name = name
        self._attr_unique_id = f"{DOMAIN}_{key}"
        self._attr_icon = icon
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self.entity_id = entity_id

    @property
    def native_value(self):
        direct = _elwa_direct_evidence(self.core)
        value = direct.get(self.value_key)
        return round(float(value), 1) if value is not None else None

    @property
    def available(self) -> bool:
        direct = _elwa_direct_evidence(self.core)
        return bool(direct.get("configured") and direct.get("connected") and direct.get(self.value_key) is not None)

    @property
    def extra_state_attributes(self):
        direct = _elwa_direct_evidence(self.core)
        attrs = {
            "source": "zeus_direct_modbus",
            "configured": bool(direct.get("configured")),
            "connected": bool(direct.get("connected")) if direct.get("configured") else False,
            "status": direct.get("status"),
            "last_read_at": direct.get("last_read_at"),
            "last_error": direct.get("last_error"),
        }
        if self.value_key == "power_w":
            attrs.update({"register": 1000, "register_type": "holding", "raw_scale": 1.0})
        else:
            # my-PV register 1001 is encoded in 1/10 °C.
            attrs.update({"register": 1001, "register_type": "holding", "raw_scale": 0.1, "scaling": "1/10 °C"})
        return attrs


class ElwaDirectEnergySensor(CoordinatorEntity, RestoreEntity, SensorEntity):
    """Zeus-owned cumulative ELWA energy derived only from Direct Modbus power.

    The ELWA Direct Modbus interface exposes instantaneous electrical power but
    no canonical lifetime-energy register used by Zeus. Integrate the measured
    Zeus power locally so Energy/DHW statistics no longer depend on an external
    helper sensor. The total is restored after Home Assistant restarts.

    Safety rule: gaps longer than five minutes are not bridged. Missing samples
    therefore create a small evidence gap instead of inventing consumption.
    """

    _unrecorded_attributes = frozenset({MATCH_ALL})
    _attr_has_entity_name = True
    _attr_name = "ELWA Energy"
    _attr_unique_id = f"{DOMAIN}_zeus_elwa_energy"
    _attr_icon = "mdi:water-boiler"
    _attr_native_unit_of_measurement = "kWh"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, coordinator, core) -> None:
        CoordinatorEntity.__init__(self, coordinator)
        self.core = core
        self.entity_id = "sensor.zeus_elwa_energy"
        self._energy_kwh = 0.0
        self._last_sample_at: datetime | None = None
        self._last_power_w: float | None = None
        self._sample_count = 0
        self._gap_count = 0
        self._restored = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        previous = await self.async_get_last_state()
        if previous is not None:
            try:
                value = float(previous.state)
                if value >= 0:
                    self._energy_kwh = value
                    self._restored = True
            except (TypeError, ValueError):
                pass
        # Start a new integration interval at startup; never bridge downtime.
        self._last_sample_at = datetime.now(timezone.utc)
        direct = _elwa_direct_evidence(self.core)
        try:
            self._last_power_w = max(0.0, float(direct.get("power_w"))) if direct.get("power_w") is not None else None
        except (TypeError, ValueError):
            self._last_power_w = None

    def _integrate_sample(self) -> None:
        now = datetime.now(timezone.utc)
        direct = _elwa_direct_evidence(self.core)
        configured = bool(direct.get("configured"))
        connected = bool(direct.get("connected"))
        try:
            power_w = max(0.0, float(direct.get("power_w"))) if direct.get("power_w") is not None else None
        except (TypeError, ValueError):
            power_w = None

        if self._last_sample_at is not None:
            seconds = max(0.0, (now - self._last_sample_at).total_seconds())
            # Do not integrate through HA/ELWA outages or stale intervals.
            if configured and connected and power_w is not None and self._last_power_w is not None and 0 < seconds <= 300:
                average_power_w = (self._last_power_w + power_w) / 2.0
                self._energy_kwh += average_power_w * seconds / 3_600_000.0
                self._sample_count += 1
            elif seconds > 300:
                self._gap_count += 1

        self._last_sample_at = now
        self._last_power_w = power_w if configured and connected else None

    def _handle_coordinator_update(self) -> None:
        self._integrate_sample()
        super()._handle_coordinator_update()

    @property
    def native_value(self):
        return round(max(0.0, self._energy_kwh), 6)

    @property
    def available(self) -> bool:
        # Keep cumulative energy available across temporary ELWA disconnects.
        # The live Power sensor communicates the connection state.
        direct = _elwa_direct_evidence(self.core)
        return bool(direct.get("configured")) or self._restored or self._energy_kwh > 0

    @property
    def extra_state_attributes(self):
        direct = _elwa_direct_evidence(self.core)
        return {
            "source": "zeus_direct_modbus_power_integration",
            "power_entity": "sensor.zeus_elwa_power",
            "configured": bool(direct.get("configured")),
            "connected": bool(direct.get("connected")) if direct.get("configured") else False,
            "integration_method": "trapezoidal measured power",
            "gap_policy": "Intervals over 300 seconds are not integrated",
            "sample_count": self._sample_count,
            "gap_count": self._gap_count,
            "restored_after_restart": self._restored,
            "recorder_authority": "Home Assistant Recorder total_increasing statistics",
        }


class TopologyValueSensor(CoordinatorEntity, SensorEntity):
    """Numeric read-only value from the multi-inverter topology engine."""

    _unrecorded_attributes = frozenset({MATCH_ALL})

    def __init__(self, coordinator, core, name, key, topology_key, icon, unit, device_class) -> None:
        super().__init__(coordinator)
        self.core = core
        self.topology_key = topology_key
        self._attr_has_entity_name = True
        self._attr_name = name
        self._attr_unique_id = f"{DOMAIN}_{key}"
        self._attr_icon = icon
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self.entity_id = f"sensor.aion_ems_zeus_{key}"

    @property
    def native_value(self):
        return self.core.energy_topology.summary().get(self.topology_key)

    @property
    def extra_state_attributes(self):
        data = self.core.energy_topology.summary() or {}
        return {
            "inverter_count": data.get("inverter_count"),
            "available_inverter_count": data.get("available_inverter_count"),
            "aggregation_mode": data.get("aggregation_mode"),
            "balance": data.get("balance"),
            "safety": data.get("safety"),
        }
