"""Historical analytics, forecasting, optimization and scheduling engines."""

from __future__ import annotations

from .finance_evidence import fixed_projection_rates, hourly_meter_finance_rows
from .measurement_evidence import finite_number, project_completed_measurements
from .heat_pump_power import choose_circuit_power, is_whole_system_meter
import math
import logging

from .heat_pump_spf import circuit_efficiency
from .heat_pump_recorder_reader import HeatPumpRecorderReader
from .heat_pump_period_windows import completed_period_windows
from .device_roles import is_consuming_load
from .period_authority import accounting_year_start, canonical_period_windows, date_in_period, trusted_data_epoch
from .forecast_v2_baseline import reconciled_hourly_baseline
from .forecast_v2_guard import condition_fallback
from .battery_projection import battery_projection_step
from .forecast_opportunity import positive_window, daylight_condition
from .device_profiles import get_device_profile

from datetime import datetime, timedelta, timezone
from typing import Any
import re
import statistics

from homeassistant.util import dt as dt_util
from homeassistant.components.energy import async_get_manager
from homeassistant.components.recorder import get_instance, history
from homeassistant.components.recorder.util import session_scope
from homeassistant.components.recorder.statistics import statistics_during_period

_LOGGER = logging.getLogger(__name__)



def read_finance_meter_statistics(hass, groups, start, end, timestamp, audit):
    """Read and normalize bounded Recorder evidence on its executor."""
    ids = {entity for group in groups.values() for entity in group}
    statistics = statistics_during_period(
        hass, start - timedelta(hours=1), end, ids, "hour", {"energy": "kWh"}, {"sum"},
    )
    return hourly_meter_finance_rows(statistics, groups, start, end, timestamp, audit,
                                     include_precision=True)


class HistoricalAnalyticsEngine:
    """Historical Analytics v2 with day, week, month and year periods."""

    def __init__(self, hass, event_bus, data_lake, registry) -> None:
        self.hass = hass
        self.event_bus = event_bus
        self.data_lake = data_lake
        self.registry = registry
        # Share the same canonical Energy Mapping instance as DataLake/DataBus.
        # Finance consumes HistoricalAnalyticsEngine.periods, so Analytics must
        # resolve the Inputs -> Solar mapping from the same source of truth.
        self.energy_mapping = data_lake.energy_mapping
        self.last = {"status": "Waiting", "summary": "Collecting historical data."}
        self._ha_energy_days: dict[str, dict[str, float]] = {}
        self._ha_daily_provenance: dict[str, dict[str, Any]] = {}
        self._comparison_measurements: list[dict[str, Any]] = []
        self._ha_energy_status: dict[str, Any] = {"status": "Not loaded"}
        # Backward-compatible battery diagnostics retained for existing UI consumers.
        self._ha_battery_days: dict[str, dict[str, float]] = {"charge": {}, "discharge": {}}
        self._ha_battery_status: dict[str, Any] = {"status": "Not loaded"}
        # Canonical completed-hour evidence used by Consumption Timing Intelligence.
        # Raw hourly rows stay internal and are never exposed as sensor attributes.
        self._ha_consumption_hourly: list[dict[str, Any]] = []
        self._ha_consumption_hourly_status: dict[str, Any] = {"status": "Not loaded"}
        # Finance-only fallback for smart-meter-only installations.  This is kept
        # separate from household-consumption timing evidence because a site can
        # legitimately have Grid + Solar + Battery without a mapped house-energy
        # statistic.  Recorder hourly mean power is integrated to kWh only when
        # canonical hourly energy-change statistics are unavailable.
        self._ha_finance_meter_hourly: list[dict[str, Any]] | None = None
        self._ha_finance_gross_exclusions: frozenset[str] = frozenset()
        self._ha_finance_other_generation = False
        self._ha_finance_grid_hourly: list[dict[str, Any]] = []
        self._ha_finance_grid_hourly_status: dict[str, Any] = {"status": "Not loaded"}

    async def async_refresh_ha_energy_battery(self) -> None:
        """Load mapped energy meters from Home Assistant long-term statistics.

        The method name is retained for compatibility with the scheduler, but it
        now refreshes every mapped Energy Dashboard meter. Daily ``change`` rows
        are the authoritative source for Zeus period cards and charts.
        """
        mappings = dict((getattr(self.registry, "data", {}) or {}).get("entity_mappings", {}) or {})
        roles = {
            "solar_energy_kwh": ("solar_energy_total", "solar_energy_today"),
            "house_energy_kwh": ("house_energy_total", "house_energy_today"),
            "grid_import_energy_kwh": ("grid_import_energy_total", "grid_import_energy_today"),
            "grid_export_energy_kwh": ("grid_export_energy_total", "grid_export_energy_today"),
            "battery_charge_energy_kwh": ("battery_charge_energy_total", "battery_charge_energy_today"),
            "battery_discharge_energy_kwh": ("battery_discharge_energy_total", "battery_discharge_energy_today"),
        }
        selected: dict[str, str] = {}
        selected_groups: dict[str, list[str]] = {}
        for key, candidates in roles.items():
            entity_id = next((str(mappings.get(field) or "").strip() for field in candidates if str(mappings.get(field) or "").strip()), "")
            if entity_id:
                selected[key] = entity_id
                selected_groups[key] = [entity_id]

        # Home Assistant Energy may contain more than one source of the same
        # physical role (most importantly multiple PV sources). The Energy
        # Dashboard sums those sources. Zeus must use the same source set rather
        # than choosing only the first imported mapping.
        try:
            manager = await async_get_manager(self.hass)
            getter = getattr(manager, "async_get_preferences", None)
            if callable(getter):
                prefs = await getter()
            else:
                prefs = getattr(manager, "data", None)
                if prefs is None:
                    prefs = getattr(manager, "preferences", None)
            prefs = dict(prefs or {})
            ha_groups: dict[str, list[str]] = {
                "solar_energy_kwh": [],
                "grid_import_energy_kwh": [],
                "grid_export_energy_kwh": [],
                "battery_charge_energy_kwh": [],
                "battery_discharge_energy_kwh": [],
            }
            for item in prefs.get("energy_sources") or []:
                if not isinstance(item, dict):
                    continue
                source_type = str(item.get("type") or "").lower()
                if source_type == "solar":
                    entity_id = str(item.get("stat_energy_from") or "").strip()
                    if entity_id:
                        ha_groups["solar_energy_kwh"].append(entity_id)
                elif source_type == "grid":
                    entity_id = str(item.get("stat_energy_from") or "").strip()
                    if entity_id:
                        ha_groups["grid_import_energy_kwh"].append(entity_id)
                    entity_id = str(item.get("stat_energy_to") or "").strip()
                    if entity_id:
                        ha_groups["grid_export_energy_kwh"].append(entity_id)
                    for flow in item.get("flow_from") or []:
                        if isinstance(flow, dict):
                            entity_id = str(flow.get("stat_energy_from") or flow.get("entity_id") or "").strip()
                            if entity_id:
                                ha_groups["grid_import_energy_kwh"].append(entity_id)
                    for flow in item.get("flow_to") or []:
                        if isinstance(flow, dict):
                            entity_id = str(flow.get("stat_energy_to") or flow.get("entity_id") or "").strip()
                            if entity_id:
                                ha_groups["grid_export_energy_kwh"].append(entity_id)
                elif source_type == "battery":
                    entity_id = str(item.get("stat_energy_from") or "").strip()
                    if entity_id:
                        ha_groups["battery_discharge_energy_kwh"].append(entity_id)
                    entity_id = str(item.get("stat_energy_to") or "").strip()
                    if entity_id:
                        ha_groups["battery_charge_energy_kwh"].append(entity_id)
            for key, values in ha_groups.items():
                unique = list(dict.fromkeys(v for v in values if v))
                if unique:
                    selected_groups[key] = unique
                    selected[key] = unique[0]
        except Exception:
            # Registry mappings remain a safe fallback if EnergyManager is not
            # available during an early startup refresh.
            pass

        entity_ids = sorted({entity_id for values in selected_groups.values() for entity_id in values})
        self._ha_finance_meter_hourly = None
        self._ha_finance_meter_audit = {"status": "Recorder finance query not run"}
        if not entity_ids:
            self._ha_energy_days = {}
            self._ha_daily_provenance = {}
            self._ha_energy_status = {"status": "No mapped energy statistic sensors"}
            self._ha_battery_days = {"charge": {}, "discharge": {}}
            self._ha_battery_status = dict(self._ha_energy_status)
            self._ha_consumption_hourly = []
            self._ha_consumption_hourly_status = dict(self._ha_energy_status)
            self._ha_finance_grid_hourly = []
            self._ha_finance_grid_hourly_status = dict(self._ha_energy_status)
            self._ha_finance_grid_hourly = []
            self._ha_finance_grid_hourly_status = dict(self._ha_energy_status)
            return
        try:
            now = dt_util.now()
            analysis_start_local = dt_util.start_of_local_day(now - timedelta(days=401))
            # Fetch one extra completed day as a warm-up baseline. Recorder can
            # report the first `change` bucket of a newly-created cumulative
            # statistic as its raw cumulative sum when no previous bucket exists.
            # We must never interpret that baseline as one day of energy.
            start_local = dt_util.start_of_local_day(now - timedelta(days=402))
            # Completed days can use Recorder's long-term day buckets.  The
            # current local day must not: a day bucket can straddle a timezone
            # boundary or lag the Energy Dashboard's in-progress window.  Query
            # today's short-term 5-minute changes from local midnight instead;
            # this mirrors the measured Home Assistant Energy window and avoids
            # carrying energy from outside the canonical local day.
            today_start = dt_util.start_of_local_day(now)
            history_response = await self.hass.services.async_call(
                "recorder", "get_statistics",
                {
                    "statistic_ids": entity_ids,
                    "start_time": start_local,
                    "end_time": today_start,
                    "period": "day",
                    "types": ["change"],
                    "units": {"energy": "kWh"},
                },
                blocking=True, return_response=True,
            )
            # Mirror Home Assistant Energy frontend semantics exactly.
            # For a Today range, getSuggestedPeriod() resolves to "hour".
            # Energy requests only `change`, then calculateStatisticsSumGrowth()
            # sums every hourly change row for each configured statistic.
            today_end = dt_util.start_of_local_day(now + timedelta(days=1)) - timedelta(microseconds=1)
            today_response = await self.hass.services.async_call(
                "recorder", "get_statistics",
                {
                    "statistic_ids": entity_ids,
                    "start_time": today_start,
                    "end_time": today_end,
                    "period": "hour",
                    "types": ["change"],
                    "units": {"energy": "kWh"},
                },
                blocking=True, return_response=True,
            )

            timing_roles = ("house_energy_kwh", "grid_import_energy_kwh", "grid_export_energy_kwh", "solar_energy_kwh", "battery_discharge_energy_kwh")
            timing_selected_groups = {
                key: list(selected_groups.get(key) or ([selected[key]] if selected.get(key) else []))
                for key in timing_roles
            }
            timing_selected = {key: values[0] for key, values in timing_selected_groups.items() if values}
            timing_ids = sorted({entity_id for values in timing_selected_groups.values() for entity_id in values})
            timing_response = {}
            if timing_ids and timing_selected.get("house_energy_kwh"):
                timing_start = dt_util.start_of_local_day(today_start - timedelta(days=30))
                timing_response = await self.hass.services.async_call(
                    "recorder", "get_statistics",
                    {
                        "statistic_ids": timing_ids,
                        "start_time": timing_start,
                        "end_time": today_start,
                        "period": "hour",
                        "types": ["change"],
                        "units": {"energy": "kWh"},
                    },
                    blocking=True, return_response=True,
                )

            raw_history = (history_response or {}).get("statistics", history_response or {})
            raw_today = (today_response or {}).get("statistics", today_response or {})
            raw_timing = (timing_response or {}).get("statistics", timing_response or {})
            result: dict[str, dict[str, float]] = {key: {} for key in roles}
            skipped_unbased_first_rows: dict[str, list[str]] = {key: [] for key in roles}
            analysis_start_date = analysis_start_local.date()
            daily_sources: dict[str, dict[str, Any]] = {}
            for key in roles:
                entity_group = list(selected_groups.get(key) or ([selected[key]] if selected.get(key) else []))
                accepted_by_day: dict[str, dict[str, int]] = {}
                invalid_days: set[str] = set()
                for entity_id in entity_group:
                    parsed_rows: list[tuple[datetime, float]] = []
                    for row in list((raw_history or {}).get(entity_id) or []):
                        if not isinstance(row, dict):
                            continue
                        value = self._ha_stat_number(row.get("change"))
                        stamp = self._ha_stat_datetime(row.get("start"))
                        if stamp is None:
                            continue
                        local_stamp = dt_util.as_local(stamp)
                        if local_stamp.date() >= now.date():
                            continue
                        if value is None or value < 0:
                            invalid_days.add(local_stamp.date().isoformat())
                            if value is None or value < -0.001:
                                continue
                        parsed_rows.append((local_stamp, value))
                    parsed_rows.sort(key=lambda item: item[0])

                    # A cumulative statistic needs one earlier bucket to establish
                    # a daily delta. If the first Recorder row for this statistic
                    # begins inside Zeus's analysis window, there is no previous
                    # baseline available. Home Assistant may then expose that first
                    # `change` as the raw lifetime cumulative sum. Exclude exactly
                    # that unbased first bucket instead of allowing an impossible
                    # record day (for example 1,686 kWh of PV in one day). If the
                    # statistic predates the analysis window, the extra warm-up day
                    # fetched above provides the baseline and no real analysis day
                    # is lost. This is applied per statistic, so source migrations
                    # are protected independently.
                    first_unbased_stamp = None
                    if parsed_rows and parsed_rows[0][0].date() >= analysis_start_date:
                        first_unbased_stamp = parsed_rows[0][0]
                        skipped_unbased_first_rows[key].append(
                            f"{entity_id}@{first_unbased_stamp.date().isoformat()}"
                        )

                    source_dates: set[str] = set()
                    previous_valid_date = None
                    for local_stamp, value in parsed_rows:
                        local_date = local_stamp.date()
                        date_key = local_date.isoformat()
                        if date_key in source_dates:
                            invalid_days.add(date_key)
                        source_dates.add(date_key)
                        adjacent = previous_valid_date == local_date - timedelta(days=1)
                        # Keep an adjacent baseline for the next bucket even if
                        # this date is outside the analysis window.
                        if value >= 0 and local_date.isoformat() not in invalid_days:
                            previous_valid_date = local_date
                        if first_unbased_stamp is not None and local_stamp == first_unbased_stamp:
                            continue
                        if local_stamp.date() < analysis_start_date:
                            # Warm-up baseline only; never expose it as a chart day.
                            continue
                        day = local_stamp.date().isoformat()
                        result[key][day] = round(result[key].get(day, 0.0) + max(value, 0.0), 4)
                        if value >= 0 and adjacent:
                            counts = accepted_by_day.setdefault(day, {})
                            counts[entity_id] = counts.get(entity_id, 0) + 1

                    # Exact equivalent of HA frontend
                    # calculateStatisticSumGrowth(): sum all non-null `change`
                    # rows returned for the selected Today/hour period.
                    today_total = 0.0
                    today_rows = 0
                    for row in list((raw_today or {}).get(entity_id) or []):
                        if not isinstance(row, dict):
                            continue
                        stamp = self._ha_stat_datetime(row.get("start"))
                        if stamp is None:
                            continue
                        local_stamp = dt_util.as_local(stamp)
                        if local_stamp.date() != now.date():
                            continue
                        value = self._ha_stat_number(row.get("change"))
                        if value is None:
                            continue
                        # HA sums returned change values; negative reset handling
                        # is already normalized by Recorder for sum statistics.
                        today_total += value
                        today_rows += 1

                    if today_rows:
                        today_key = now.date().isoformat()
                        result[key][today_key] = round(
                            result[key].get(today_key, 0.0) + today_total, 4
                        )
                for day, counts in accepted_by_day.items():
                    if day not in invalid_days and counts == dict.fromkeys(entity_group, 1):
                        daily_sources.setdefault(day, {})[key] = {
                            "method": "recorder_daily_change", "sources": entity_group,
                        }
            self._ha_energy_days = result
            self._ha_daily_provenance = daily_sources

            hourly_by_start: dict[str, dict[str, Any]] = {}
            for key, entity_group in timing_selected_groups.items():
                for entity_id in entity_group:
                    for row in list((raw_timing or {}).get(entity_id) or []):
                        if not isinstance(row, dict):
                            continue
                        value = self._ha_stat_number(row.get("change"))
                        stamp = self._ha_stat_datetime(row.get("start"))
                        if value is None or stamp is None or value < -0.001:
                            continue
                        local_stamp = dt_util.as_local(stamp)
                        if local_stamp >= today_start:
                            continue
                        bucket = local_stamp.replace(minute=0, second=0, microsecond=0)
                        bucket_key = bucket.isoformat()
                        target = hourly_by_start.setdefault(bucket_key, {"start": bucket_key})
                        target[key] = round(target.get(key, 0.0) + max(value, 0.0), 4)

            # Include the current local day's hourly/change rows as well.  This
            # keeps the private hourly evidence useful for time-of-use Finance
            # without exposing large arrays as sensor attributes.
            for key in timing_roles:
                for entity_id in list(selected_groups.get(key) or ([selected[key]] if selected.get(key) else [])):
                    for row in list((raw_today or {}).get(entity_id) or []):
                        if not isinstance(row, dict):
                            continue
                        value = self._ha_stat_number(row.get("change"))
                        stamp = self._ha_stat_datetime(row.get("start"))
                        if value is None or stamp is None or value < -0.001:
                            continue
                        local_stamp = dt_util.as_local(stamp)
                        if local_stamp.date() != now.date():
                            continue
                        bucket = local_stamp.replace(minute=0, second=0, microsecond=0)
                        bucket_key = bucket.isoformat()
                        target = hourly_by_start.setdefault(bucket_key, {"start": bucket_key})
                        target[key] = round(target.get(key, 0.0) + max(value, 0.0), 4)

            self._ha_consumption_hourly = [
                row for _, row in sorted(hourly_by_start.items())
                if row.get("house_energy_kwh") is not None
            ]
            completed_hour_days = sorted({
                str(row.get("start") or "")[:10] for row in self._ha_consumption_hourly
                if row.get("start")
            })
            self._ha_consumption_hourly_status = {
                "status": "Ready" if self._ha_consumption_hourly else "No completed hourly consumption statistics",
                "source": "Home Assistant Recorder statistics · completed hourly change",
                "entities": timing_selected,
                "hour_count": len(self._ha_consumption_hourly),
                "completed_day_count": len(completed_hour_days),
                "refreshed_at": now.isoformat(),
            }

            # v16.0.22: Finance fallback for the exact topology Zeus supports:
            # one signed smart meter, with Zeus-derived import/export power and no
            # separate house-consumption energy sensor.  TOU Finance previously
            # depended exclusively on energy-statistic `change` rows, which left
            # these installations with valid kWh totals but zero priced hours.
            #
            # Prefer explicit import/export power mappings (including
            # sensor.zeus_import / sensor.zeus_export).  If they are not mapped,
            # use the signed grid-power sensor and its configured sign convention.
            # Only completed Recorder hours are integrated, so a partial current
            # hour is never extrapolated to a full hour.
            finance_cfg = (self.registry.data.get("sources", {}) or {}).get("tariffs") or {}
            finance_groups = {key: selected_groups.get(key, []) for key in roles}
            # The same meter registered on multiple channels does not prove
            # separate gross flows. Keep grid pricing independent of this check.
            from collections import Counter
            occurrences = Counter(entity for group in finance_groups.values() for entity in group)
            self._ha_finance_gross_exclusions = frozenset(
                key for key, group in finance_groups.items() if any(occurrences[entity] > 1 for entity in group)
            )
            if any(device.get("hybrid_inverter") for device in self.registry.data.get("devices", [])):
                self._ha_finance_gross_exclusions |= {"solar_energy_kwh"}
            self._ha_finance_other_generation = any(
                mappings.get(f"{source}_{field}")
                for source in ("wind", "generator") for field in ("power", "energy_today", "energy_total")
            )
            fin_ids = sorted({entity for group in finance_groups.values() for entity in group})
            if finance_cfg.get("enabled") and fin_ids:
                start_utc = dt_util.as_utc(analysis_start_local)
                if (epoch := trusted_data_epoch()) is not None:
                    start_utc = max(start_utc, dt_util.as_utc(epoch))
                end_utc = dt_util.as_utc(now).replace(minute=0, second=0, microsecond=0)
                try:
                    meter_audit = {"status": "Recorder finance query completed"}
                    self._ha_finance_meter_hourly = await get_instance(self.hass).async_add_executor_job(
                        read_finance_meter_statistics, self.hass, finance_groups,
                        start_utc, end_utc, self._ha_stat_datetime, meter_audit,
                    )
                    meter_audit["gross_excluded_channels"] = sorted(self._ha_finance_gross_exclusions)
                    self._ha_finance_meter_audit = meter_audit
                except Exception as err:
                    self._ha_finance_meter_audit = {"status": "Recorder finance query failed", "error_type": type(err).__name__}
                    _LOGGER.debug("Dated grid meter statistics unavailable: %s", err)
                    self._ha_finance_meter_hourly = []

            self._ha_finance_grid_hourly = []
            self._ha_finance_grid_hourly_status = {"status": "Not available"}
            grid_import_power_entity = str(mappings.get("grid_import_power") or "").strip()
            grid_export_power_entity = str(mappings.get("grid_export_power") or "").strip()
            grid_power_entity = str(mappings.get("grid_power") or "").strip()
            power_ids = [x for x in (grid_import_power_entity, grid_export_power_entity, grid_power_entity) if x]
            power_ids = list(dict.fromkeys(power_ids))
            if power_ids:
                try:
                    finance_start = dt_util.start_of_local_day(now - timedelta(days=401))
                    if (epoch := trusted_data_epoch()) is not None:
                        finance_start = max(finance_start, epoch)
                    completed_hour_end = dt_util.as_utc(now).replace(minute=0, second=0, microsecond=0)
                    power_response = await self.hass.services.async_call(
                        "recorder", "get_statistics",
                        {
                            "statistic_ids": power_ids,
                            "start_time": finance_start,
                            "end_time": completed_hour_end,
                            "period": "hour",
                            "types": ["mean"],
                            "units": {"power": "W"},
                        },
                        blocking=True, return_response=True,
                    )
                    raw_power = (power_response or {}).get("statistics", power_response or {})
                    finance_by_start: dict[str, dict[str, Any]] = {}

                    def _add_power_rows(entity_id: str, role: str) -> None:
                        if not entity_id:
                            return
                        for prow in list((raw_power or {}).get(entity_id) or []):
                            if not isinstance(prow, dict):
                                continue
                            watts = self._ha_stat_number(prow.get("mean"))
                            stamp = self._ha_stat_datetime(prow.get("start"))
                            if watts is None or stamp is None:
                                continue
                            bucket = dt_util.as_utc(stamp)
                            if bucket < dt_util.as_utc(finance_start) or bucket + timedelta(hours=1) > dt_util.as_utc(now):
                                continue
                            key = bucket.isoformat()
                            target = finance_by_start.setdefault(key, {"start": key})
                            if role == "import":
                                target["grid_import_energy_kwh"] = round(
                                    target.get("grid_import_energy_kwh", 0.0) + max(float(watts), 0.0) / 1000.0, 6
                                )
                            elif role == "export":
                                target["grid_export_energy_kwh"] = round(
                                    target.get("grid_export_energy_kwh", 0.0) + max(float(watts), 0.0) / 1000.0, 6
                                )
                            else:
                                options = dict((getattr(self.registry, "data", {}) or {}).get("mapping_options", {}) or {})
                                sign = str(options.get("grid_power_sign") or "positive_import")
                                normalized = float(watts) if sign == "positive_import" else -float(watts)
                                target["grid_import_energy_kwh"] = round(max(normalized, 0.0) / 1000.0, 6)
                                target["grid_export_energy_kwh"] = round(max(-normalized, 0.0) / 1000.0, 6)

                    if grid_import_power_entity or grid_export_power_entity:
                        _add_power_rows(grid_import_power_entity, "import")
                        _add_power_rows(grid_export_power_entity, "export")
                        finance_source = "Recorder hourly mean · separate grid import/export power"
                        finance_entities = {
                            "grid_import_power": grid_import_power_entity or None,
                            "grid_export_power": grid_export_power_entity or None,
                        }
                    elif grid_power_entity:
                        _add_power_rows(grid_power_entity, "signed")
                        finance_source = "Recorder hourly mean · signed smart-meter power split by Zeus"
                        finance_entities = {"grid_power": grid_power_entity}
                    else:
                        finance_source = "Unavailable"
                        finance_entities = {}

                    self._ha_finance_grid_hourly = [
                        row for _, row in sorted(finance_by_start.items())
                        if (
                            row.get("grid_import_energy_kwh") is not None
                            or row.get("grid_export_energy_kwh") is not None
                        )
                    ]
                    self._ha_finance_grid_hourly_status = {
                        "status": "Ready" if self._ha_finance_grid_hourly else "No completed grid-power hours",
                        "source": finance_source,
                        "entities": finance_entities,
                        "hour_count": len(self._ha_finance_grid_hourly),
                        "refreshed_at": now.isoformat(),
                    }
                except Exception as err:
                    self._ha_finance_grid_hourly = []
                    self._ha_finance_grid_hourly_status = {
                        "status": "Unavailable",
                        "error": str(err)[:180],
                        "refreshed_at": now.isoformat(),
                    }

            display_entities = {
                key: (values[0] if len(values) == 1 else " + ".join(values))
                for key, values in selected_groups.items() if values
            }
            self._ha_energy_status = {
                "status": "Ready",
                "source": "Home Assistant Energy source set + Recorder statistics · local-day aligned",
                "today_battery_authority": "Exact HA Energy semantics · hourly Recorder changes",
                "today_energy_method": "sum hourly change rows from local midnight to end of day",
                "entities": display_entities,
                "entity_sets": {key: list(values) for key, values in selected_groups.items() if values},
                "ha_energy_battery_charge_entities": list(selected_groups.get("battery_charge_energy_kwh") or []),
                "ha_energy_battery_discharge_entities": list(selected_groups.get("battery_discharge_energy_kwh") or []),
                "days": {key: len(values) for key, values in result.items()},
                "baseline_guard": {
                    "status": "Protected",
                    "rule": "First cumulative-statistic day is excluded when no prior Recorder baseline exists.",
                    "skipped_first_rows": {
                        key: list(values) for key, values in skipped_unbased_first_rows.items() if values
                    },
                    "skipped_count": sum(len(values) for values in skipped_unbased_first_rows.values()),
                },
                "refreshed_at": now.isoformat(),
            }
            self._ha_battery_days = {
                "charge": dict(result.get("battery_charge_energy_kwh", {})),
                "discharge": dict(result.get("battery_discharge_energy_kwh", {})),
            }
            self._ha_battery_status = {
                "status": "Ready",
                "source": self._ha_energy_status["source"],
                "today_authority": self._ha_energy_status.get("today_battery_authority"),
                "charge_entity": selected.get("battery_charge_energy_kwh"),
                "charge_entities": list(selected_groups.get("battery_charge_energy_kwh") or []),
                "discharge_entities": list(selected_groups.get("battery_discharge_energy_kwh") or []),
                "discharge_entity": selected.get("battery_discharge_energy_kwh"),
                "charge_days": len(self._ha_battery_days["charge"]),
                "discharge_days": len(self._ha_battery_days["discharge"]),
                "refreshed_at": now.isoformat(),
            }
        except Exception as err:
            self._ha_energy_days = {}
            self._ha_daily_provenance = {}
            self._ha_energy_status = {
                "status": "Home Assistant energy statistics unavailable",
                "error": f"{type(err).__name__}: {err}",
                "entities": selected,
            }
            self._ha_battery_days = {"charge": {}, "discharge": {}}
            self._ha_battery_status = dict(self._ha_energy_status)
            self._ha_consumption_hourly = []
            self._ha_consumption_hourly_status = dict(self._ha_energy_status)

    @staticmethod
    def _ha_stat_number(value: Any) -> float | None:
        return finite_number(value)

    @staticmethod
    def _ha_stat_datetime(value: Any) -> datetime | None:
        if isinstance(value, datetime):
            stamp = value
        elif isinstance(value, str):
            try:
                stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
        else:
            try:
                numeric = float(value)
                if numeric > 10_000_000_000:
                    numeric /= 1000.0
                stamp = datetime.fromtimestamp(numeric, tz=timezone.utc)
            except (TypeError, ValueError, OSError):
                return None
        return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)

    def _mapped_today_overlay(self) -> dict[str, Any]:
        """Return live mapped daily-reset energy totals for the current local day.

        Daily-reset mappings are the current-day authority. Recorder statistics
        remain the authority for completed days and longer historical windows.
        This keeps backend Briefing/Efficiency consumers aligned with the same
        live Today values already exposed by the Zeus frontend.
        """
        mappings = dict((getattr(self.registry, "data", {}) or {}).get("entity_mappings", {}) or {})
        roles = {
            "solar_energy_kwh": "solar_energy_today",
            "house_energy_kwh": "house_energy_today",
            "grid_import_energy_kwh": "grid_import_energy_today",
            "grid_export_energy_kwh": "grid_export_energy_today",
            "battery_charge_energy_kwh": "battery_charge_energy_today",
            "battery_discharge_energy_kwh": "battery_discharge_energy_today",
        }
        out: dict[str, Any] = {}
        battery_role_entities = {
            str(mappings.get(field) or "").strip()
            for field in (
                "battery_charge_energy_today", "battery_discharge_energy_today",
                "battery_charge_energy_total", "battery_discharge_energy_total",
                "battery_energy_total",
            )
            if str(mappings.get(field) or "").strip()
        }
        for key, field in roles.items():
            entity_id = str(mappings.get(field) or "").strip()
            if not entity_id:
                continue
            # A battery energy entity must never be accepted as Solar Today,
            # even if it was accidentally selected in a generic energy picker.
            if field == "solar_energy_today" and entity_id in battery_role_entities:
                out["solar_energy_kwh_mapping_rejected"] = True
                out["solar_energy_kwh_mapping_rejected_reason"] = "entity_also_mapped_as_battery_energy"
                out["solar_energy_kwh_mapping_rejected_entity"] = entity_id
                continue
            state = self.hass.states.get(entity_id)
            if state is None or str(state.state).strip().lower() in {"", "unknown", "unavailable", "none"}:
                continue
            # This entity is explicitly mapped in a *_today slot, so the mapping
            # itself defines it as the current-day authority. Home Assistant
            # Utility Meter / daily-reset sensors commonly expose state_class
            # total or total_increasing even though their state resets each day.
            # Rejecting those classes here incorrectly replaced the user's mapped
            # daily meter with a partial Recorder/integration fallback. Lifetime
            # cumulative meters belong in the corresponding *_total slot instead.
            try:
                value = float(state.state)
            except (TypeError, ValueError):
                continue
            unit = str(state.attributes.get("unit_of_measurement") or "kWh").strip().lower()
            if unit == "wh":
                value /= 1000.0
            elif unit == "mwh":
                value *= 1000.0
            elif unit not in {"kwh", "kilowatt-hour", "kilowatt-hours"}:
                continue
            if key == "solar_energy_kwh":
                # Reuse the persisted local-day guard from DataLake. A sleeping
                # inverter's zero must not erase daytime PV production in the
                # canonical analytics / forecast-actual history.
                today = dt_util.now().date().isoformat()
                day_row = (self.data_lake.data.get("daily_summaries") or {}).get(today, {})
                if str(day_row.get("solar_daily_guard_source") or "") == entity_id:
                    value = max(value, float(day_row.get("solar_daily_guard_max_kwh", 0.0) or 0.0))
            out[key] = round(max(value, 0.0), 4)
            out[f"{key}_method"] = "mapped_daily_energy"
            out[f"{key}_source"] = entity_id
        return out

    @staticmethod
    def _aggregate(rows: list[dict[str, Any]], label: str) -> dict[str, Any]:
        keys = [
            "solar_energy_kwh", "house_energy_kwh", "grid_import_energy_kwh",
            "grid_export_energy_kwh", "battery_charge_energy_kwh",
            "battery_discharge_energy_kwh",
        ]
        result: dict[str, Any] = {"label": label, "day_count": len(rows)}
        for key in keys:
            result[key] = round(sum(float(row.get(key, 0) or 0) for row in rows), 3)
        result["peak_solar_power_w"] = round(max((float(r.get("peak_solar_power_w", 0) or 0) for r in rows), default=0), 1)
        result["peak_house_power_w"] = round(max((float(r.get("peak_house_power_w", 0) or 0) for r in rows), default=0), 1)
        solar = result["solar_energy_kwh"]
        house = result["house_energy_kwh"]
        imported = result["grid_import_energy_kwh"]
        exported = result["grid_export_energy_kwh"]
        battery_discharge = result["battery_discharge_energy_kwh"]

        # v14.0.0-alpha.22.13.4.1.3: do not assume every exported kWh came
        # from current-period PV.  Battery discharge (and future local sources)
        # can contribute to grid export, so ``solar - total export`` can produce
        # a false zero solar-utilisation result when total export exceeds PV.
        # The canonical home/grid boundary proves how much of house demand was
        # supplied locally.  Allocate measured battery support first, then only
        # the remaining proven local-home supply to direct solar, capped by PV.
        local_home_supply = max(house - imported, 0.0)
        battery_to_home = min(max(battery_discharge, 0.0), local_home_supply)
        direct_solar = min(max(solar, 0.0), max(local_home_supply - battery_to_home, 0.0))
        result["battery_support_to_home_kwh"] = round(battery_to_home, 3)
        result["direct_solar_consumption_kwh"] = round(direct_solar, 3)
        result["self_consumption_percent"] = round(direct_solar / solar * 100, 1) if solar > 0 else None
        result["self_sufficiency_percent"] = round(local_home_supply / house * 100, 1) if house > 0 else None
        result["grid_dependency_percent"] = round(imported / house * 100, 1) if house > 0 else None
        result["export_exceeds_solar"] = bool(exported > solar + 0.05)
        result["export_source_note"] = (
            "Measured grid export exceeds measured PV; export therefore includes stored/other energy or a source-period mismatch. "
            "Zeus does not subtract total export from PV utilisation."
            if result["export_exceeds_solar"] else None
        )
        return result

    @staticmethod
    def _comparison(current: dict[str, Any], previous: dict[str, Any]) -> dict[str, Any]:
        out = {}
        for key in ("solar_energy_kwh", "house_energy_kwh", "grid_import_energy_kwh", "grid_export_energy_kwh"):
            cur = float(current.get(key, 0) or 0)
            prev = float(previous.get(key, 0) or 0)
            out[key] = {"difference_kwh": round(cur - prev, 3), "percent": round((cur - prev) / prev * 100, 1) if prev > 0 else None}
        return out

    def refresh(self) -> dict[str, Any]:
        raw_daily = self.data_lake.data.get("daily_summaries", {})
        daily = {day: dict(row or {}) for day, row in (raw_daily or {}).items()}

        # Home Assistant Recorder statistics are authoritative for every mapped
        # energy meter. Overlay all available daily changes before aggregation so
        # cards, charts, comparisons and averages consume one coherent dataset.
        stat_entities = (self._ha_energy_status.get("entities") or {}) if isinstance(self._ha_energy_status, dict) else {}
        devices = (getattr(self.registry, "data", {}) or {}).get("devices", [])
        hybrid_devices = [d for d in devices if isinstance(d, dict) and bool(d.get("hybrid_inverter"))]
        # Solar period ownership follows the canonical Inputs mapping.
        hybrid_true_pv_entity = str((self.energy_mapping.mappings or {}).get("solar_power") or "").strip()
        hybrid_true_pv_configured = bool(hybrid_true_pv_entity)
        now = dt_util.now()
        today_key = now.date().isoformat()
        all_stat_days = set()
        for values in self._ha_energy_days.values():
            all_stat_days.update(values)
        recorder_overlays: dict[str, dict[str, Any]] = {}
        for day in all_stat_days:
            row = daily.setdefault(day, {"date": day})
            for energy_key, values in self._ha_energy_days.items():
                if day not in values or finite_number(values[day]) is None:
                    continue
                recorder_overlays.setdefault(day, {})[energy_key] = (
                    getattr(self, "_ha_daily_provenance", {}).get(day, {}).get(energy_key)
                )
                # HYBRID + True PV is a strict canonical boundary: the mapped
                # inverter AC energy statistic may include battery discharge and
                # must never overwrite solar energy reconstructed from the
                # dedicated photovoltaic power sensor. Other mapped meters remain
                # authoritative as before.
                if energy_key == "solar_energy_kwh" and hybrid_true_pv_configured:
                    recorder_value = max(float(values[day] or 0.0), 0.0)
                    if day == today_key:
                        # In-progress HA Energy solar statistics can carry a
                        # day-boundary residue when the source set itself is
                        # composed of daily-reset inverter meters. On hybrid
                        # systems that can make "Solar Today" show nighttime
                        # energy that did not come from PV.
                        #
                        # Completed days remain authoritative from Recorder, but
                        # the current local day is owned by the dedicated True-PV
                        # input/integrator (or an explicit mapped daily PV meter
                        # applied later by _mapped_today_overlay()).
                        row["solar_energy_ha_source_set_today_rejected_kwh"] = round(recorder_value, 4)
                        row["solar_energy_ha_source_set_today_rejected_source"] = stat_entities.get(energy_key)
                        row["solar_energy_ha_source_set_today_rejected_reason"] = "hybrid_current_day_uses_true_pv_authority"
                        row["solar_true_pv_live_entity"] = hybrid_true_pv_entity
                        continue
                    # Completed calendar days may safely use the same configured
                    # HA Energy solar source set that feeds the Energy Dashboard.
                    row["solar_energy_kwh"] = round(recorder_value, 4)
                    row["solar_energy_kwh_method"] = "home_assistant_energy_source_set_statistics"
                    row["solar_energy_kwh_source"] = stat_entities.get(energy_key)
                    row["solar_true_pv_live_entity"] = hybrid_true_pv_entity
                    continue
                recorder_value = max(float(values[day] or 0.0), 0.0)
                if day == today_key and energy_key in {"battery_charge_energy_kwh", "battery_discharge_energy_kwh"}:
                    # Home Assistant Recorder is the canonical authority for the
                    # in-progress Energy Dashboard day. Never merge a DataLake
                    # power-integration/lifetime value with it via max(): doing so
                    # can double-count battery movement and inflate Today.
                    row[energy_key] = round(recorder_value, 4)
                    row[f"{energy_key}_method"] = "home_assistant_energy_statistics_today"
                    row[f"{energy_key}_source"] = stat_entities.get(energy_key) or row.get(f"{energy_key}_source")
                    continue
                row[energy_key] = recorder_value
                row[f"{energy_key}_method"] = "home_assistant_energy_statistics"
                row[f"{energy_key}_source"] = stat_entities.get(energy_key)

            # Home Assistant's home-consumption series is commonly derived from
            # source flows rather than mapped as a dedicated meter. Reproduce the
            # same balance only when no authoritative house statistic exists.
            if day not in self._ha_energy_days.get("house_energy_kwh", {}):
                required = ("solar_energy_kwh", "grid_import_energy_kwh", "grid_export_energy_kwh")
                if all(key in row for key in required):
                    house = (
                        float(row.get("solar_energy_kwh", 0) or 0)
                        + float(row.get("grid_import_energy_kwh", 0) or 0)
                        + float(row.get("battery_discharge_energy_kwh", 0) or 0)
                        - float(row.get("grid_export_energy_kwh", 0) or 0)
                        - float(row.get("battery_charge_energy_kwh", 0) or 0)
                    )
                    row["house_energy_kwh"] = round(max(house, 0.0), 4)
                    row["house_energy_kwh_method"] = "home_assistant_energy_flow_balance"
                    row["house_energy_kwh_source"] = "derived from HA Energy statistics"

        # Filter the per-refresh projection, retaining archived rows on disk.
        daily = {day: row for day, row in daily.items()
                 if date_in_period(datetime.fromisoformat(day).date(), "total", now.date())}
        ordered_days = sorted(daily)
        rows = [daily[d] for d in ordered_days]
        yesterday_key = (now.date() - timedelta(days=1)).isoformat()
        today_row = daily.get(today_key, {"date": today_key})
        yesterday_row = daily.get(yesterday_key, {"date": yesterday_key})
        # Current-day daily-reset mappings are authoritative for every backend
        # consumer (Briefing, Home Efficiency, Finance and intelligence).
        # This prevents those engines from seeing stale/partial Recorder Today
        # values while the normal Zeus cards already show the mapped live meter.
        mapped_today = self._mapped_today_overlay()
        if mapped_today:
            today_row.update(mapped_today)
            daily[today_key] = today_row
        if hybrid_true_pv_configured:
            # Live True-PV power remains the instantaneous authority and fallback
            # integration source. If a mapped daily-reset solar-energy meter is
            # available, however, it is the authoritative Today energy total.
            true_pv_today = max(float(today_row.get("solar_true_pv_integrated_kwh", 0.0) or 0.0), 0.0)
            mapped_solar_source = str((getattr(self.registry, "data", {}) or {}).get("entity_mappings", {}).get("solar_energy_today") or "").strip()
            mapped_solar_active = bool(mapped_solar_source and today_row.get("solar_energy_kwh_source") == mapped_solar_source)
            ha_solar_active = bool(
                today_key in (self._ha_energy_days.get("solar_energy_kwh", {}) or {})
                and today_row.get("solar_energy_kwh_method") == "home_assistant_energy_source_set_statistics"
            )
            # A hybrid inverter's generic AC-energy statistic can include
            # battery discharge and must never become Today's solar production.
            # Only a dedicated mapped daily PV meter or an explicit HA Energy
            # solar source may override the canonical true-PV power integration.
            if mapped_solar_active or ha_solar_active:
                canonical_today = max(float(today_row.get("solar_energy_kwh", true_pv_today) or 0.0), 0.0)
            else:
                canonical_today = true_pv_today
                today_row["solar_energy_kwh_method"] = "inputs_solar_power_integration"
                today_row["solar_energy_kwh_source"] = hybrid_true_pv_entity
                today_row["solar_hybrid_generic_energy_rejected"] = True
            today_row["hybrid_true_pv_configured"] = True
            today_row["hybrid_true_pv_entity"] = hybrid_true_pv_entity
            today_row["solar_true_pv_integrated_kwh"] = round(true_pv_today, 4)
            today_row["solar_energy_kwh"] = round(canonical_today, 4)

        # v16.0.29: smart-meter-only current-day Home Energy reconstruction.
        #
        # A supported Zeus topology can have Solar + Battery + one signed smart
        # meter without a dedicated house-consumption energy meter. Completed HA
        # Recorder days already reconstruct Home from conservation of energy, but
        # Today could remain at the DataLake default/incomplete 0.0 kWh. That made
        # Whole Home Intelligence report 0 kWh home / solar / battery even while
        # Finance correctly saw grid import/export and live Energy Flow showed a
        # battery-powered house.
        #
        # When no authoritative house-energy mapping/statistic exists for Today,
        # reconstruct the site boundary:
        #
        #   Home = PV + Grid Import + Battery Discharge
        #          - Grid Export - Battery Charge
        #
        # Do not apply this when other generation (wind/generator) is configured,
        # because the five-term balance would then be incomplete.
        entity_mappings = dict((getattr(self.registry, "data", {}) or {}).get("entity_mappings", {}) or {})
        explicit_house_energy = bool(
            str(entity_mappings.get("house_energy_today") or "").strip()
            or str(entity_mappings.get("house_energy_total") or "").strip()
        )
        recorder_house_today = bool(today_key in (self._ha_energy_days.get("house_energy_kwh", {}) or {}))
        mappings_now = dict(self.energy_mapping.mappings or {})
        other_generation_configured = any(
            str(mappings_now.get(field) or "").strip()
            for field in ("wind_power", "generator_power")
        )
        boundary_keys = (
            "solar_energy_kwh",
            "grid_import_energy_kwh",
            "grid_export_energy_kwh",
            "battery_charge_energy_kwh",
            "battery_discharge_energy_kwh",
        )
        if (
            not explicit_house_energy
            and not recorder_house_today
            and not other_generation_configured
            and all(today_row.get(key) is not None for key in boundary_keys)
        ):
            boundary_house = max(
                0.0,
                float(today_row.get("solar_energy_kwh", 0.0) or 0.0)
                + float(today_row.get("grid_import_energy_kwh", 0.0) or 0.0)
                + float(today_row.get("battery_discharge_energy_kwh", 0.0) or 0.0)
                - float(today_row.get("grid_export_energy_kwh", 0.0) or 0.0)
                - float(today_row.get("battery_charge_energy_kwh", 0.0) or 0.0),
            )
            today_row["house_energy_kwh"] = round(boundary_house, 4)
            today_row["house_energy_kwh_method"] = "current_day_energy_flow_balance"
            today_row["house_energy_kwh_source"] = "Solar + Grid + Battery conservation"
            today_row["house_energy_boundary_reconstructed"] = True
            daily[today_key] = today_row

        # Match Home Assistant Energy calendar periods. A Week is the current
        # local ISO week (Monday through today), not a rolling seven-day window.
        # Rolling windows are still exposed separately for comparisons/averages.
        today_date = now.date()
        period_windows = canonical_period_windows(now)
        week_start = (today_date - timedelta(days=today_date.weekday()))
        previous_week_start = week_start - timedelta(days=7)
        # Comparisons use an aligned prior window. On Monday, for example, the
        # current week is compared with the previous Monday only rather than a
        # complete seven-day week. This keeps Performance Intelligence fair
        # during an in-progress calendar period.
        previous_week_end = previous_week_start + (today_date - week_start)

        month_start = today_date.replace(day=1)
        previous_month_last = month_start - timedelta(days=1)
        previous_month_start = previous_month_last.replace(day=1)
        previous_month_end = min(
            previous_month_start + (today_date - month_start),
            previous_month_last,
        )

        year_start = accounting_year_start(today_date)
        previous_year_start = accounting_year_start(year_start - timedelta(days=1))
        previous_year_end = min(year_start - timedelta(days=1),
                                previous_year_start + (today_date - year_start))

        dated_rows = [(datetime.fromisoformat(day).date(), row) for day, row in zip(ordered_days, rows)]
        week_rows = [row for day, row in dated_rows if date_in_period(day, "week", today_date)]
        prev_week_rows = [row for day, row in dated_rows if previous_week_start <= day <= previous_week_end]
        prev_month_rows = [row for day, row in dated_rows if previous_month_start <= day <= previous_month_end]
        prev_year_rows = [row for day, row in dated_rows if previous_year_start <= day <= previous_year_end]
        rolling_7_rows = [row for day, row in dated_rows if today_date - timedelta(days=6) <= day <= today_date]
        rolling_30_rows = [row for day, row in dated_rows if today_date - timedelta(days=29) <= day <= today_date]
        completed_7_rows = [row for day, row in dated_rows if today_date - timedelta(days=7) <= day < today_date]
        completed_30_rows = [row for day, row in dated_rows if today_date - timedelta(days=30) <= day < today_date]
        self.finance_today_measurements = project_completed_measurements({**today_row, "date": today_key}, {
            key: {"method": "recorder_current_day"} for key, rows in self._ha_energy_days.items()
            if today_key in rows and key not in mapped_today
            and not (key == "solar_energy_kwh" and hybrid_true_pv_configured)
        })
        for key in mapped_today:
            if key in self.finance_today_measurements and finite_number(mapped_today[key]) is not None:
                self.finance_today_measurements[key] = mapped_today[key]
        self._comparison_measurements = [
            project_completed_measurements(row, recorder_overlays.get(day.isoformat(), {}))
            for day, row in dated_rows if today_date - timedelta(days=45) <= day < today_date
        ]
        month_rows = [row for day, row in dated_rows if date_in_period(day, "month", today_date)]
        year_rows = [row for day, row in dated_rows if date_in_period(day, "year", today_date)]
        today = self._aggregate([today_row] if today_key in daily else [], "today")
        # Preserve authoritative source/method/backfill diagnostics for Today.
        # The generic aggregate intentionally sums numeric energy fields, but
        # the Battery page also needs to know exactly how those values were built.
        for energy_key in ("solar_energy_kwh", "battery_charge_energy_kwh", "battery_discharge_energy_kwh"):
            for suffix in (
                "method", "source", "seeded_at", "backfill_period",
                "cycle_start", "day_definition", "backfill_rows",
                "positive_change_rows", "last_delta_kwh",
            ):
                source_key = f"{energy_key}_{suffix}"
                if source_key in today_row:
                    today[source_key] = today_row.get(source_key)
        for key in ("hybrid_true_pv_configured", "hybrid_true_pv_entity", "solar_true_pv_integrated_kwh", "solar_energy_raw_ac_kwh", "solar_hybrid_correction_kwh"):
            if key in today_row:
                today[key] = today_row.get(key)
        yesterday = self._aggregate([yesterday_row] if yesterday_key in daily else [], "yesterday")
        week = self._aggregate(week_rows, "last_7_days")
        previous_week = self._aggregate(prev_week_rows, "previous_week_aligned")
        month = self._aggregate(month_rows, "this_month")
        previous_month = self._aggregate(prev_month_rows, "previous_month_aligned")
        year = self._aggregate(year_rows, "this_year")
        previous_year = self._aggregate(prev_year_rows, "previous_year_aligned")
        best_solar = max(rows, key=lambda x: x.get("solar_energy_kwh", 0), default=None)
        peak_load = max(rows, key=lambda x: x.get("peak_house_power_w", 0), default=None)
        self.last = {
            "status": "Ready" if rows else "Waiting",
            "day_count": len(rows),
            "period_authority": {name: window.as_dict() for name, window in period_windows.items()},
            "periods": {"today": today, "yesterday": yesterday, "week": week, "month": month, "year": year},
            "comparison": {
                "today_vs_yesterday": self._comparison(today, yesterday),
                "week_vs_previous_week": self._comparison(week, previous_week),
                "month_vs_previous_month": self._comparison(month, previous_month),
                "year_vs_previous_year": self._comparison(year, previous_year),
            },
            "comparison_periods": {
                "today": {"label": "Previous day", "available": bool(yesterday.get("day_count", 0)), "row_count": int(yesterday.get("day_count", 0) or 0), "data": yesterday},
                "week": {"label": "Previous week · aligned", "available": bool(prev_week_rows), "row_count": len(prev_week_rows), "start": previous_week_start.isoformat(), "end": previous_week_end.isoformat(), "data": previous_week},
                "month": {"label": "Previous month · aligned", "available": bool(prev_month_rows), "row_count": len(prev_month_rows), "start": previous_month_start.isoformat(), "end": previous_month_end.isoformat(), "data": previous_month},
                "year": {"label": "Previous year · aligned", "available": bool(prev_year_rows), "row_count": len(prev_year_rows), "start": previous_year_start.isoformat(), "end": previous_year_end.isoformat(), "data": previous_year},
            },
            "last_7_days": rolling_7_rows,
            "last_30_days": rolling_30_rows,
            "completed_7_days": completed_7_rows,
            "completed_30_days": completed_30_rows,
            "chart_history": {
                "today": [today_row] if today_key in daily else [],
                "week": week_rows,
                "rolling_7": rolling_7_rows,
                "rolling_30": rolling_30_rows,
                "month": month_rows,
                "year": year_rows,
                "total": rows,
            },
            "best_solar_day": best_solar,
            "peak_consumption_day": peak_load,
            "summary": (f"Today: solar {today['solar_energy_kwh']:.2f} kWh, consumption {today['house_energy_kwh']:.2f} kWh, import {today['grid_import_energy_kwh']:.2f} kWh, export {today['grid_export_energy_kwh']:.2f} kWh." if rows else "Collecting the first minute-level samples."),
            "energy_methods": {k: today_row.get(f"{k}_method", "power_integration") for k in ("solar_energy_kwh", "house_energy_kwh", "grid_import_energy_kwh", "grid_export_energy_kwh", "battery_charge_energy_kwh", "battery_discharge_energy_kwh")},
            "energy_sources": {k: today_row.get(f"{k}_source") for k in ("solar_energy_kwh", "house_energy_kwh", "grid_import_energy_kwh", "grid_export_energy_kwh", "battery_charge_energy_kwh", "battery_discharge_energy_kwh")},
            "method_note": "Mapped energy periods use one canonical local-day table from Home Assistant Recorder long-term statistics. Week is the current local ISO week; rolling 7/30-day rows are separate and used only for historical comparisons.",
            "period_boundaries": {
                "timezone": str(dt_util.DEFAULT_TIME_ZONE),
                "today": today_key,
                "week_start": week_start.isoformat(),
                "month_start": today_key[:7] + "-01",
                "year_start": today_key[:4] + "-01-01",
            },
            "energy_statistics": dict(self._ha_energy_status),
            "battery_energy_statistics": dict(self._ha_battery_status),
            "safety": "Read-only historical analytics.",
        }
        self.event_bus.publish("HistoricalAnalyticsUpdated", "AnalyticsEngine", {"day_count": len(rows)})
        return self.last

    @staticmethod
    def _compact_chart_row(row: dict[str, Any]) -> dict[str, Any]:
        """Return only chart fields required by the frontend."""
        keys = (
            "date",
            "solar_energy_kwh",
            "house_energy_kwh",
            "grid_import_energy_kwh",
            "grid_export_energy_kwh",
            "battery_charge_energy_kwh",
            "battery_discharge_energy_kwh",
            "self_sufficiency_percent",
        )
        return {key: row.get(key) for key in keys if row.get(key) is not None}

    def _recorder_chart_history(self) -> dict[str, list[dict[str, Any]]]:
        """Build compact chart series without duplicating them in summary attributes."""
        data = self.last or {}
        raw_charts = data.get("chart_history", {}) or {}

        def compact(rows):
            return [self._compact_chart_row(row) for row in (rows or [])]

        def bucket(rows, mode):
            grouped: dict[str, list[dict[str, Any]]] = {}
            for row in rows or []:
                date = str(row.get("date") or "")
                if not date:
                    continue
                key = date[:7] if mode == "month" else date[:4]
                grouped.setdefault(key, []).append(row)
            result = []
            for key in sorted(grouped):
                aggregate = self._aggregate(grouped[key], key)
                aggregate["date"] = key
                result.append(self._compact_chart_row(aggregate))
            return result

        total_rows = raw_charts.get("total", []) or []
        return {
            "today": compact(raw_charts.get("today", []))[:1],
            "week": compact(raw_charts.get("week", []))[-7:],
            "rolling_7": compact(raw_charts.get("rolling_7", []))[-7:],
            "rolling_30": compact(raw_charts.get("rolling_30", []))[-30:],
            "month": compact(raw_charts.get("month", []))[-31:],
            "year": bucket(raw_charts.get("year", []), "month")[-12:],
            "total": bucket(total_rows, "year")[-20:],
        }

    def recorder_summary(self) -> dict[str, Any]:
        """Return summary-only attributes safe for Home Assistant Recorder.

        Chart arrays are intentionally published by the dedicated Historical Chart
        Data entity, preventing this summary sensor from exceeding the 16 KiB
        Recorder attribute limit as measured history grows.
        """
        data = self.last or {}
        periods = data.get("periods", {}) or {}
        total_rows = (data.get("chart_history", {}) or {}).get("total", []) or []
        total_aggregate = self._aggregate(total_rows, "total")
        return {
            "status": data.get("status"),
            "day_count": data.get("day_count"),
            "periods": {
                key: periods.get(key, {})
                for key in ("today", "week", "month", "year")
            },
            "total": total_aggregate,
            "comparison": data.get("comparison", {}),
            "comparison_periods": data.get("comparison_periods", {}),
            "best_solar_day": self._compact_chart_row(data.get("best_solar_day") or {}),
            "peak_consumption_day": self._compact_chart_row(data.get("peak_consumption_day") or {}),
            "summary": data.get("summary"),
            "energy_methods": data.get("energy_methods", {}),
            "energy_sources": data.get("energy_sources", {}),
            "method_note": data.get("method_note"),
            "period_boundaries": data.get("period_boundaries", {}),
            "safety": data.get("safety"),
            "recorder_safe": True,
            "detail_entity": "sensor.aion_ems_zeus_historical_chart_data",
            "history_resolution": {
                "today": "daily", "week": "daily", "rolling_7": "daily",
                "rolling_30": "daily", "month": "daily", "year": "monthly", "total": "yearly"
            },
        }

    def recorder_chart_data(self) -> dict[str, Any]:
        """Return compact chart arrays on a dedicated bounded entity."""
        chart_history = self._recorder_chart_history()
        return {
            "status": (self.last or {}).get("status"),
            "day_count": (self.last or {}).get("day_count"),
            "chart_history": chart_history,
            "recorder_safe": True,
            "history_resolution": {
                "today": "daily", "week": "daily", "rolling_7": "daily",
                "rolling_30": "daily", "month": "daily", "year": "monthly", "total": "yearly"
            },
        }

    def _explorer_rows(self, days: int | None = None, current_year: bool = False) -> list[dict[str, Any]]:
        """Canonical completed daily rows for Historical Energy Explorer.

        The current partial local day is always excluded. Missing days remain
        missing rather than being converted to measured zero.
        """
        rows = list(((self.last or {}).get("chart_history", {}) or {}).get("total", []) or [])
        today = dt_util.now().date()
        prepared: list[tuple[date, dict[str, Any]]] = []
        for row in rows:
            try:
                day = datetime.fromisoformat(str(row.get("date") or "")[:10]).date()
            except (TypeError, ValueError):
                continue
            if day >= today:
                continue
            if current_year and day.year != today.year:
                continue
            prepared.append((day, row))
        prepared.sort(key=lambda item: item[0])
        if days is not None:
            cutoff = today - timedelta(days=max(1, int(days)))
            prepared = [item for item in prepared if item[0] >= cutoff]
        return [row for _day, row in prepared]

    @staticmethod
    def _explorer_columnar(rows: list[dict[str, Any]], precision: int = 2) -> dict[str, Any]:
        """Recorder-efficient columnar daily series with explicit date keys."""
        metrics = {
            "solar": "solar_energy_kwh",
            "consumption": "house_energy_kwh",
            "import": "grid_import_energy_kwh",
            "export": "grid_export_energy_kwh",
            "battery": None,
            "self_sufficiency": "self_sufficiency_percent",
        }
        base_day = None
        if rows:
            try:
                base_day = datetime.fromisoformat(str(rows[0].get("date") or "")[:10]).date()
            except (TypeError, ValueError):
                base_day = None
        out: dict[str, Any] = {"base_date": base_day.isoformat() if base_day else None, "day_offsets": [], **{key: [] for key in metrics}}
        for row in rows:
            try:
                row_day = datetime.fromisoformat(str(row.get("date") or "")[:10]).date()
                offset = (row_day - base_day).days if base_day else None
            except (TypeError, ValueError):
                offset = None
            out["day_offsets"].append(offset)
            for name, key in metrics.items():
                if name == "battery":
                    values = (row.get("battery_charge_energy_kwh"), row.get("battery_discharge_energy_kwh"))
                    if not any(v is not None for v in values):
                        value = None
                    else:
                        value = sum(max(0.0, float(v or 0)) for v in values)
                else:
                    value = row.get(key) if key else None
                    if name == "self_sufficiency" and value is None:
                        home = max(0.0, float(row.get("house_energy_kwh") or 0))
                        solar = max(0.0, float(row.get("solar_energy_kwh") or 0))
                        export = max(0.0, float(row.get("grid_export_energy_kwh") or 0))
                        discharge = max(0.0, float(row.get("battery_discharge_energy_kwh") or 0))
                        direct = min(max(solar - export, 0.0), home)
                        value = min(home, direct + discharge) / home * 100.0 if home > 0 else None
                if value is None:
                    out[name].append(None)
                    continue
                try:
                    number = float(value)
                except (TypeError, ValueError):
                    out[name].append(None)
                    continue
                out[name].append(round(number, precision))
        return out

    def recorder_explorer_recent_data(self) -> dict[str, Any]:
        rows = self._explorer_rows(days=90)
        return {
            "status": (self.last or {}).get("status"),
            "series": self._explorer_columnar(rows, 2),
            "completed_day_count": len(rows),
            "range_days": 90,
            "as_of_date": dt_util.now().date().isoformat(),
            "current_partial_day_excluded": True,
            "missing_days_are_not_zero": True,
            "recorder_safe": True,
        }

    def recorder_explorer_year_data(self) -> dict[str, Any]:
        rows = self._explorer_rows(current_year=True)
        # One-decimal energy precision keeps a full 365-day daily series safely
        # bounded for Home Assistant Recorder while preserving explorer utility.
        return {
            "status": (self.last or {}).get("status"),
            "year": dt_util.now().year,
            "series": self._explorer_columnar(rows, 1),
            "completed_day_count": len(rows),
            "resolution": "daily",
            "energy_precision_kwh": 0.1,
            "current_partial_day_excluded": True,
            "missing_days_are_not_zero": True,
            "recorder_safe": True,
        }

    def recorder_battery_performance_evidence(self) -> dict[str, Any]:
        """Return compact completed-day battery evidence for Battery Performance Intelligence.

        This uses the same canonical daily history table as Battery Statistics and
        Historical Energy Explorer. The current partial local day is excluded, and
        missing measurements remain missing rather than being converted to zero.
        """
        rows = self._explorer_rows(current_year=True)
        today = dt_util.now().date()

        def row_day(row: dict[str, Any]):
            try:
                return datetime.fromisoformat(str(row.get("date") or "")[:10]).date()
            except (TypeError, ValueError):
                return None

        def measured_battery_rows(source: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return [
                row for row in source
                if row.get("battery_charge_energy_kwh") is not None
                or row.get("battery_discharge_energy_kwh") is not None
            ]

        def aggregate(source: list[dict[str, Any]], label: str) -> dict[str, Any]:
            measured = measured_battery_rows(source)
            if not measured:
                return {
                    "label": label, "completed_day_count": 0, "available": False,
                    "battery_charge_kwh": None, "battery_discharge_kwh": None,
                    "house_energy_kwh": None, "solar_energy_kwh": None,
                    "grid_import_energy_kwh": None, "strongest_charge_day": None,
                    "strongest_discharge_day": None,
                }

            def total(key: str) -> float:
                values = [row.get(key) for row in measured if row.get(key) is not None]
                return round(sum(max(0.0, float(value or 0)) for value in values), 3) if values else 0.0

            def strongest(key: str):
                candidates = [row for row in measured if row.get(key) is not None]
                if not candidates:
                    return None
                row = max(candidates, key=lambda item: max(0.0, float(item.get(key) or 0)))
                return {
                    "date": str(row.get("date") or "")[:10],
                    "kwh": round(max(0.0, float(row.get(key) or 0)), 3),
                }

            return {
                "label": label,
                "completed_day_count": len(measured),
                "available": True,
                "battery_charge_kwh": total("battery_charge_energy_kwh"),
                "battery_discharge_kwh": total("battery_discharge_energy_kwh"),
                "house_energy_kwh": total("house_energy_kwh"),
                "solar_energy_kwh": total("solar_energy_kwh"),
                "grid_import_energy_kwh": total("grid_import_energy_kwh"),
                "strongest_charge_day": strongest("battery_charge_energy_kwh"),
                "strongest_discharge_day": strongest("battery_discharge_energy_kwh"),
            }

        latest = rows[-1:] if rows else []
        rolling_week = [row for row in rows if (day := row_day(row)) is not None and day >= today - timedelta(days=7)]
        current_month = [row for row in rows if (day := row_day(row)) is not None and day.year == today.year and day.month == today.month]
        current_year = [row for row in rows if (day := row_day(row)) is not None and day.year == today.year]

        # Battery activity trend interpretation uses the latest six completed
        # measured battery days, even across a year boundary.  It deliberately
        # compares activity only; no battery-health or degradation inference is
        # made from throughput or participation.
        recent_rows = measured_battery_rows(self._explorer_rows(days=30))
        trend_rows = recent_rows[-6:]

        def average(source: list[dict[str, Any]], key: str) -> float | None:
            values = [max(0.0, float(row.get(key) or 0)) for row in source if row.get(key) is not None]
            return sum(values) / len(values) if values else None

        def direction(change: float | None, stable_band: float) -> str:
            if change is None or abs(change) < stable_band:
                return "Stable"
            return "Rising" if change > 0 else "Falling"

        comparison: dict[str, Any] = {
            "available": False,
            "required_completed_days": 6,
            "completed_day_count": len(trend_rows),
            "evidence_period": "Latest 3 completed measured battery days compared with the previous 3",
            "evidence_boundary": "Battery activity trends describe measured use. They do not establish state of health, degradation, efficiency loss or a fault.",
        }
        if len(trend_rows) >= 6:
            previous, recent = trend_rows[-6:-3], trend_rows[-3:]
            previous_throughput = sum((average(previous, key) or 0.0) for key in ("battery_charge_energy_kwh", "battery_discharge_energy_kwh"))
            recent_throughput = sum((average(recent, key) or 0.0) for key in ("battery_charge_energy_kwh", "battery_discharge_energy_kwh"))
            throughput_change = ((recent_throughput - previous_throughput) / previous_throughput * 100.0) if previous_throughput > 0 else None

            def participation(source: list[dict[str, Any]]) -> float | None:
                discharge = sum(max(0.0, float(row.get("battery_discharge_energy_kwh") or 0)) for row in source if row.get("battery_discharge_energy_kwh") is not None)
                house = sum(max(0.0, float(row.get("house_energy_kwh") or 0)) for row in source if row.get("house_energy_kwh") is not None)
                return discharge / house * 100.0 if house > 0 else None

            previous_participation = participation(previous)
            recent_participation = participation(recent)
            participation_change = (recent_participation - previous_participation) if previous_participation is not None and recent_participation is not None else None
            throughput_direction = direction(throughput_change, 5.0)
            participation_direction = direction(participation_change, 2.0)
            if throughput_change is None:
                headline = "Battery activity comparison is available"
            elif throughput_direction == "Stable":
                headline = "Battery activity is broadly stable"
            else:
                headline = f"Battery activity is {throughput_direction.lower()} {abs(throughput_change):.1f}%"
            participation_text = "Battery participation could not be compared from the available household evidence."
            if participation_change is not None:
                participation_text = f"Battery participation is {participation_direction.lower()} by {abs(participation_change):.1f} percentage points." if participation_direction != "Stable" else "Battery participation is broadly stable."
            comparison.update({
                "available": True,
                "previous_avg_throughput_kwh": round(previous_throughput, 3),
                "recent_avg_throughput_kwh": round(recent_throughput, 3),
                "throughput_change_percent": round(throughput_change, 1) if throughput_change is not None else None,
                "throughput_direction": throughput_direction,
                "previous_participation_percent": round(previous_participation, 1) if previous_participation is not None else None,
                "recent_participation_percent": round(recent_participation, 1) if recent_participation is not None else None,
                "participation_change_points": round(participation_change, 1) if participation_change is not None else None,
                "participation_direction": participation_direction,
                "headline": headline,
                "interpretation": f"Average daily battery throughput moved from {previous_throughput:.2f} kWh to {recent_throughput:.2f} kWh. {participation_text}",
            })

        # Phase 1 learned round-trip-efficiency evidence. This is deliberately
        # advisory only: Zeus does not feed this value into planning/finance yet.
        # Daily charge/discharge totals are not cycle-paired and can be biased by
        # net SOC drift, so implausible ratios are rejected rather than corrected.
        rte_rows = measured_battery_rows(self._explorer_rows(days=45))[-30:]
        rte_charge = sum(max(0.0, float(row.get("battery_charge_energy_kwh") or 0)) for row in rte_rows if row.get("battery_charge_energy_kwh") is not None)
        rte_discharge = sum(max(0.0, float(row.get("battery_discharge_energy_kwh") or 0)) for row in rte_rows if row.get("battery_discharge_energy_kwh") is not None)
        home_settings = dict((getattr(self.registry, "data", {}) or {}).get("home_settings", {}) or {})
        profile = home_settings.get("battery_profile") if isinstance(home_settings.get("battery_profile"), dict) else {}
        capacity = profile.get("capacity_kwh") or profile.get("usable_capacity_kwh") or home_settings.get("battery_capacity_kwh")
        try:
            capacity_kwh = float(capacity) if capacity is not None else 0.0
        except (TypeError, ValueError):
            capacity_kwh = 0.0
        ratio = (rte_discharge / rte_charge) if rte_charge > 0.01 else None
        equivalent_cycles = ((rte_charge + rte_discharge) / (2.0 * capacity_kwh)) if capacity_kwh > 0 else None
        plausible = ratio is not None and 0.50 <= ratio <= 1.00
        enough_days = len(rte_rows) >= 7
        enough_cycles = equivalent_cycles is not None and equivalent_cycles >= 2.0
        if not plausible:
            rte_status = "learning" if ratio is None else "soc_drift_or_unmatched_period"
            learned_rte = None
        elif enough_days and enough_cycles:
            rte_status = "supported" if len(rte_rows) >= 21 and equivalent_cycles >= 5.0 else "provisional"
            learned_rte = ratio
        else:
            rte_status = "learning"
            learned_rte = ratio
        day_score = min(50.0, len(rte_rows) / 21.0 * 50.0)
        cycle_score = min(30.0, (equivalent_cycles or 0.0) / 5.0 * 30.0)
        plausibility_score = 20.0 if plausible else 0.0
        confidence = round(day_score + cycle_score + plausibility_score)
        learned_rte_evidence = {
            "status": rte_status,
            "round_trip_efficiency": round(learned_rte, 4) if learned_rte is not None else None,
            "round_trip_efficiency_percent": round(learned_rte * 100.0, 1) if learned_rte is not None else None,
            "derived_charge_efficiency": round(learned_rte ** 0.5, 4) if learned_rte is not None else None,
            "derived_discharge_efficiency": round(learned_rte ** 0.5, 4) if learned_rte is not None else None,
            "evidence_days": len(rte_rows),
            "charged_kwh": round(rte_charge, 3),
            "discharged_kwh": round(rte_discharge, 3),
            "equivalent_cycles": round(equivalent_cycles, 2) if equivalent_cycles is not None else None,
            "confidence_percent": max(0, min(98, confidence)),
            "confidence_label": "High" if confidence >= 80 else ("Medium" if confidence >= 55 else "Learning"),
            "planning_active": False,
            "method": "completed-day discharge energy / charge energy; sqrt(RTE) is shown as the symmetric directional planning approximation",
            "boundary": "Advisory evidence only. Daily totals are not cycle-paired; net SOC drift can bias the ratio. Zeus will not apply learned RTE to forecasts or finance until the evidence model is promoted in a later phase.",
        }

        return {
            "status": (self.last or {}).get("status"),
            "periods": {
                "today": aggregate(latest, "Latest completed measured day"),
                "week": aggregate(rolling_week, "Latest 7 completed calendar days"),
                "month": aggregate(current_month, "Current month · completed measured days"),
                "year": aggregate(current_year, "Current year · completed measured days"),
            },
            "comparison": comparison,
            "learned_rte": learned_rte_evidence,
            "current_partial_day_excluded": True,
            "missing_evidence_is_not_zero": True,
            "source": "canonical_daily_history",
            "recorder_safe": True,
        }

    def recorder_solar_performance_evidence(self) -> dict[str, Any]:
        """Compact completed-day evidence for Solar Performance Intelligence.

        Solar activity is described from canonical measured daily history only.
        The current partial local day is excluded.  Relationships with household
        demand, export and grid import are context, not proof of weather,
        shading, equipment health, curtailment or any other underlying cause.
        """
        rows = self._explorer_rows(days=90)
        today = dt_util.now().date()

        def row_day(row: dict[str, Any]):
            try:
                return datetime.fromisoformat(str(row.get("date") or "")[:10]).date()
            except (TypeError, ValueError):
                return None

        measured = [row for row in rows if row.get("solar_energy_kwh") is not None]

        def aggregate(source: list[dict[str, Any]], label: str) -> dict[str, Any]:
            source = [row for row in source if row.get("solar_energy_kwh") is not None]
            if not source:
                return {
                    "label": label, "completed_day_count": 0, "available": False,
                    "solar_energy_kwh": None, "house_energy_kwh": None,
                    "grid_export_energy_kwh": None, "grid_import_energy_kwh": None,
                    "local_solar_use_kwh": None, "local_use_share_percent": None,
                    "strongest_solar_day": None,
                }

            def total(key: str) -> float | None:
                values = [row.get(key) for row in source if row.get(key) is not None]
                if not values:
                    return None
                return round(sum(max(0.0, float(value or 0)) for value in values), 3)

            solar = total("solar_energy_kwh") or 0.0
            house = total("house_energy_kwh")
            exported = total("grid_export_energy_kwh")
            imported = total("grid_import_energy_kwh")
            local_use = None if exported is None else max(0.0, solar - exported)
            local_share = (local_use / solar * 100.0) if local_use is not None and solar > 0 else None
            strongest = max(source, key=lambda item: max(0.0, float(item.get("solar_energy_kwh") or 0)))
            return {
                "label": label,
                "completed_day_count": len(source),
                "available": True,
                "solar_energy_kwh": round(solar, 3),
                "house_energy_kwh": house,
                "grid_export_energy_kwh": exported,
                "grid_import_energy_kwh": imported,
                "local_solar_use_kwh": round(local_use, 3) if local_use is not None else None,
                "local_use_share_percent": round(local_share, 1) if local_share is not None else None,
                "strongest_solar_day": {
                    "date": str(strongest.get("date") or "")[:10],
                    "kwh": round(max(0.0, float(strongest.get("solar_energy_kwh") or 0)), 3),
                },
            }

        latest = measured[-1:] if measured else []
        rolling_week = [row for row in measured if (day := row_day(row)) is not None and day >= today - timedelta(days=7)]
        current_month = [row for row in measured if (day := row_day(row)) is not None and day.year == today.year and day.month == today.month]
        current_year = [row for row in measured if (day := row_day(row)) is not None and day.year == today.year]

        trend_rows = measured[-6:]
        comparison: dict[str, Any] = {
            "available": False,
            "required_completed_days": 6,
            "completed_day_count": len(trend_rows),
            "evidence_period": "Latest 3 completed measured solar days compared with the previous 3",
            "evidence_boundary": "Solar energy trends describe measured production and energy routing. They do not establish weather, shading, curtailment, equipment health, degradation or a fault.",
        }

        if len(trend_rows) >= 6:
            previous, recent = trend_rows[-6:-3], trend_rows[-3:]

            def avg(source: list[dict[str, Any]], key: str) -> float | None:
                values = [max(0.0, float(row.get(key) or 0)) for row in source if row.get(key) is not None]
                return sum(values) / len(values) if values else None

            def total(source: list[dict[str, Any]], key: str) -> float | None:
                values = [max(0.0, float(row.get(key) or 0)) for row in source if row.get(key) is not None]
                return sum(values) if values else None

            previous_avg = avg(previous, "solar_energy_kwh")
            recent_avg = avg(recent, "solar_energy_kwh")
            production_change = ((recent_avg - previous_avg) / previous_avg * 100.0) if previous_avg and recent_avg is not None else None

            def local_share(source: list[dict[str, Any]]) -> float | None:
                solar = total(source, "solar_energy_kwh")
                exported = total(source, "grid_export_energy_kwh")
                if solar is None or exported is None or solar <= 0:
                    return None
                return max(0.0, solar - exported) / solar * 100.0

            previous_share, recent_share = local_share(previous), local_share(recent)
            share_change = recent_share - previous_share if previous_share is not None and recent_share is not None else None

            def direction(value: float | None, stable_band: float) -> str:
                if value is None or abs(value) < stable_band:
                    return "Stable"
                return "Rising" if value > 0 else "Falling"

            production_direction = direction(production_change, 5.0)
            share_direction = direction(share_change, 2.0)
            if production_change is None:
                headline = "Solar production comparison is available"
            elif production_direction == "Stable":
                headline = "Solar production is broadly stable"
            else:
                headline = f"Solar production is {production_direction.lower()} {abs(production_change):.1f}%"

            routing_text = "Local solar-use share could not be compared because export evidence is incomplete."
            if share_change is not None:
                routing_text = (
                    f"Local solar-use share is {share_direction.lower()} by {abs(share_change):.1f} percentage points."
                    if share_direction != "Stable" else
                    "Local solar-use share is broadly stable."
                )
            comparison.update({
                "available": True,
                "previous_avg_solar_kwh": round(previous_avg, 3) if previous_avg is not None else None,
                "recent_avg_solar_kwh": round(recent_avg, 3) if recent_avg is not None else None,
                "production_change_percent": round(production_change, 1) if production_change is not None else None,
                "production_direction": production_direction,
                "previous_local_use_share_percent": round(previous_share, 1) if previous_share is not None else None,
                "recent_local_use_share_percent": round(recent_share, 1) if recent_share is not None else None,
                "local_use_share_change_points": round(share_change, 1) if share_change is not None else None,
                "local_use_share_direction": share_direction,
                "headline": headline,
                "interpretation": f"Average daily solar production moved from {previous_avg:.2f} kWh to {recent_avg:.2f} kWh. {routing_text}" if previous_avg is not None and recent_avg is not None else routing_text,
            })

        pattern_rows = measured[-30:]
        pattern: dict[str, Any] = {
            "available": False,
            "required_completed_days": 7,
            "completed_day_count": len(pattern_rows),
            "evidence_period": "Latest up to 30 completed measured solar days",
            "evidence_boundary": "Production variability and relative strong/weak days describe measured output only. They do not establish weather, shading, curtailment, clipping, equipment health, degradation or a fault.",
        }
        if len(pattern_rows) >= 7:
            values = [max(0.0, float(row.get("solar_energy_kwh") or 0)) for row in pattern_rows]
            mean = sum(values) / len(values)
            variance = sum((value - mean) ** 2 for value in values) / len(values)
            stddev = variance ** 0.5
            cv = (stddev / mean * 100.0) if mean > 0 else None
            ordered = sorted(values)
            median = ordered[len(ordered)//2] if len(ordered)%2 else (ordered[len(ordered)//2-1]+ordered[len(ordered)//2])/2
            strongest = max(pattern_rows, key=lambda row: max(0.0, float(row.get("solar_energy_kwh") or 0)))
            weakest = min(pattern_rows, key=lambda row: max(0.0, float(row.get("solar_energy_kwh") or 0)))
            strong_threshold = mean * 1.20
            weak_threshold = mean * 0.80
            strong_days = sum(1 for value in values if value >= strong_threshold)
            weak_days = sum(1 for value in values if value <= weak_threshold)
            if cv is None:
                consistency = "Unclassified"
            elif cv < 15.0:
                consistency = "Consistent"
            elif cv < 30.0:
                consistency = "Variable"
            else:
                consistency = "Highly variable"
            pattern.update({
                "available": True,
                "average_solar_kwh": round(mean, 3),
                "median_solar_kwh": round(median, 3),
                "standard_deviation_kwh": round(stddev, 3),
                "coefficient_of_variation_percent": round(cv, 1) if cv is not None else None,
                "consistency": consistency,
                "strong_day_count": strong_days,
                "weak_day_count": weak_days,
                "relative_threshold_percent": 20.0,
                "strongest_day": {"date": str(strongest.get("date") or "")[:10], "kwh": round(max(0.0, float(strongest.get("solar_energy_kwh") or 0)), 3)},
                "weakest_day": {"date": str(weakest.get("date") or "")[:10], "kwh": round(max(0.0, float(weakest.get("solar_energy_kwh") or 0)), 3)},
                "headline": f"Measured solar production is {consistency.lower()}",
                "interpretation": f"Across {len(values)} completed measured days, daily solar production averaged {mean:.2f} kWh with {cv:.1f}% relative variability. {strong_days} day(s) were at least 20% above the window average and {weak_days} day(s) were at least 20% below it." if cv is not None else "Measured solar production pattern is available.",
            })

        utilization_rows = [
            row for row in measured[-30:]
            if row.get("grid_export_energy_kwh") is not None
        ]
        utilization: dict[str, Any] = {
            "available": False,
            "required_completed_days": 7,
            "completed_day_count": len(utilization_rows),
            "evidence_period": "Latest up to 30 completed measured solar days with export evidence",
            "evidence_boundary": "Solar utilization describes measured daily energy routing. It does not establish instantaneous power flow, appliance-level use, weather, curtailment, equipment health or a fault.",
        }
        if len(utilization_rows) >= 7:
            solar_total = sum(max(0.0, float(row.get("solar_energy_kwh") or 0)) for row in utilization_rows)
            export_total = sum(max(0.0, float(row.get("grid_export_energy_kwh") or 0)) for row in utilization_rows)
            local_total = max(0.0, solar_total - export_total)
            local_share = local_total / solar_total * 100.0 if solar_total > 0 else None
            export_share = export_total / solar_total * 100.0 if solar_total > 0 else None

            daily = []
            for row in utilization_rows:
                solar_day = max(0.0, float(row.get("solar_energy_kwh") or 0))
                export_day = max(0.0, float(row.get("grid_export_energy_kwh") or 0))
                local_day = max(0.0, solar_day - export_day)
                local_day_share = local_day / solar_day * 100.0 if solar_day > 0 else None
                export_day_share = export_day / solar_day * 100.0 if solar_day > 0 else None
                daily.append({
                    "date": str(row.get("date") or "")[:10],
                    "solar_kwh": solar_day,
                    "local_kwh": local_day,
                    "export_kwh": export_day,
                    "local_share_percent": local_day_share,
                    "export_share_percent": export_day_share,
                })

            export_heavy_days = sum(1 for row in daily if row["export_share_percent"] is not None and row["export_share_percent"] >= 50.0)
            local_heavy_days = sum(1 for row in daily if row["local_share_percent"] is not None and row["local_share_percent"] >= 50.0)
            strongest_export = max(daily, key=lambda row: row["export_kwh"])
            strongest_local = max(daily, key=lambda row: row["local_kwh"])

            if local_share is None:
                routing_profile = "Unclassified"
            elif local_share >= 65.0:
                routing_profile = "Local-use dominant"
            elif local_share >= 35.0:
                routing_profile = "Mixed routing"
            else:
                routing_profile = "Export dominant"

            utilization.update({
                "available": True,
                "routing_profile": routing_profile,
                "solar_energy_kwh": round(solar_total, 3),
                "local_solar_use_kwh": round(local_total, 3),
                "grid_export_energy_kwh": round(export_total, 3),
                "local_use_share_percent": round(local_share, 1) if local_share is not None else None,
                "export_share_percent": round(export_share, 1) if export_share is not None else None,
                "export_heavy_day_count": export_heavy_days,
                "local_use_heavy_day_count": local_heavy_days,
                "strongest_export_day": {
                    "date": strongest_export["date"],
                    "kwh": round(strongest_export["export_kwh"], 3),
                    "share_percent": round(strongest_export["export_share_percent"], 1) if strongest_export["export_share_percent"] is not None else None,
                },
                "strongest_local_use_day": {
                    "date": strongest_local["date"],
                    "kwh": round(strongest_local["local_kwh"], 3),
                    "share_percent": round(strongest_local["local_share_percent"], 1) if strongest_local["local_share_percent"] is not None else None,
                },
                "headline": f"Solar routing is {routing_profile.lower()}",
                "interpretation": (
                    f"Across {len(daily)} completed measured days with export evidence, "
                    f"{local_share:.1f}% of measured solar remained behind the meter and "
                    f"{export_share:.1f}% was exported. {export_heavy_days} day(s) were export-heavy "
                    f"and {local_heavy_days} day(s) were local-use-heavy."
                ) if local_share is not None and export_share is not None else
                "Measured solar routing is available.",
            })

        opportunity_rows = [
            row for row in measured[-30:]
            if row.get("grid_export_energy_kwh") is not None
        ]
        opportunity: dict[str, Any] = {
            "available": False,
            "required_completed_days": 7,
            "completed_day_count": len(opportunity_rows),
            "evidence_period": "Latest up to 30 completed measured solar days with export evidence",
            "evidence_boundary": "This is a measured opportunity signal, not proof that flexible demand exists, that loads can be shifted, or that changing operation would improve cost, comfort or equipment performance.",
        }
        if len(opportunity_rows) >= 7:
            solar_values = [max(0.0, float(row.get("solar_energy_kwh") or 0)) for row in opportunity_rows]
            avg_solar = sum(solar_values) / len(solar_values)
            high_threshold = avg_solar * 1.20
            low_threshold = avg_solar * 0.80

            enriched = []
            for row in opportunity_rows:
                solar_day = max(0.0, float(row.get("solar_energy_kwh") or 0))
                export_day = max(0.0, float(row.get("grid_export_energy_kwh") or 0))
                local_day = max(0.0, solar_day - export_day)
                export_share_day = export_day / solar_day * 100.0 if solar_day > 0 else None
                local_share_day = local_day / solar_day * 100.0 if solar_day > 0 else None
                enriched.append({
                    "date": str(row.get("date") or "")[:10],
                    "solar_kwh": solar_day,
                    "export_kwh": export_day,
                    "local_kwh": local_day,
                    "export_share_percent": export_share_day,
                    "local_share_percent": local_share_day,
                })

            high_export_days = [
                row for row in enriched
                if row["solar_kwh"] >= high_threshold
                and row["export_share_percent"] is not None
                and row["export_share_percent"] >= 50.0
            ]
            lower_local_days = [
                row for row in enriched
                if row["solar_kwh"] <= low_threshold
                and row["local_share_percent"] is not None
                and row["local_share_percent"] >= 50.0
            ]
            solar_total = sum(row["solar_kwh"] for row in enriched)
            export_total = sum(row["export_kwh"] for row in enriched)
            export_share = export_total / solar_total * 100.0 if solar_total > 0 else None

            if export_share is None:
                signal = "Unclassified"
            elif export_share >= 60.0 and len(high_export_days) >= max(2, round(len(enriched) * 0.15)):
                signal = "Strong"
            elif export_share >= 35.0 or len(high_export_days) >= 2:
                signal = "Moderate"
            else:
                signal = "Limited"

            if signal == "Strong":
                headline = "Frequent measured solar surplus deserves planning attention"
                interpretation = (
                    f"{len(high_export_days)} high-production day(s) were also export-heavy in the evidence window, "
                    f"while {export_share:.1f}% of measured solar energy was exported overall. "
                    "This identifies a strong measured surplus pattern that Zeus can use for recommendation planning."
                )
            elif signal == "Moderate":
                headline = "Measured solar surplus creates a planning opportunity"
                interpretation = (
                    f"{len(high_export_days)} high-production day(s) were also export-heavy, and "
                    f"{export_share:.1f}% of measured solar energy was exported overall. "
                    "The pattern is meaningful enough to consider in recommendation planning."
                )
            else:
                headline = "Measured solar surplus opportunity is limited"
                interpretation = (
                    f"{len(high_export_days)} high-production day(s) were also export-heavy, and "
                    f"{export_share:.1f}% of measured solar energy was exported overall. "
                    "The current evidence does not show a strong recurring surplus pattern."
                ) if export_share is not None else "The current evidence is insufficient to characterize a recurring surplus opportunity."

            opportunity.update({
                "available": True,
                "signal": signal,
                "average_solar_kwh": round(avg_solar, 3),
                "high_production_threshold_kwh": round(high_threshold, 3),
                "low_production_threshold_kwh": round(low_threshold, 3),
                "high_production_export_heavy_day_count": len(high_export_days),
                "lower_production_local_use_heavy_day_count": len(lower_local_days),
                "measured_export_kwh": round(export_total, 3),
                "measured_export_share_percent": round(export_share, 1) if export_share is not None else None,
                "headline": headline,
                "interpretation": interpretation,
                "planning_note": "Zeus may use this measured pattern to prioritize recommendation-only ideas. It does not control equipment and does not assume any specific load is flexible.",
            })

        return {
            "status": (self.last or {}).get("status"),
            "periods": {
                "today": aggregate(latest, "Latest completed measured solar day"),
                "week": aggregate(rolling_week, "Latest 7 completed calendar days"),
                "month": aggregate(current_month, "Current month · completed measured days"),
                "year": aggregate(current_year, "Current year · completed measured days"),
            },
            "comparison": comparison,
            "pattern": pattern,
            "utilization": utilization,
            "opportunity": opportunity,
            "current_partial_day_excluded": True,
            "missing_evidence_is_not_zero": True,
            "source": "canonical_daily_history",
            "recorder_safe": True,
        }

    def recorder_consumption_intelligence_evidence(self) -> dict[str, Any]:
        """Recorder-safe completed-day evidence for Consumption Intelligence.

        Uses canonical whole-home measured daily history.  The current partial
        local day is excluded and missing consumption is never converted into
        measured zero.  Whole-home energy patterns do not identify which device
        or behavior caused a change.
        """
        rows = self._explorer_rows(days=90)
        measured = [row for row in rows if row.get("house_energy_kwh") is not None]

        def total(source: list[dict[str, Any]], key: str) -> float | None:
            values = [max(0.0, float(row.get(key) or 0)) for row in source if row.get(key) is not None]
            return sum(values) if values else None

        recent_rows = measured[-30:]
        summary: dict[str, Any] = {
            "available": False,
            "required_completed_days": 7,
            "completed_day_count": len(recent_rows),
            "evidence_period": "Latest up to 30 completed measured consumption days",
            "evidence_boundary": "Whole-home consumption measurements describe demand patterns only. They do not identify which device, occupant behavior or external condition caused a change.",
        }
        if len(recent_rows) >= 7:
            values = [max(0.0, float(row.get("house_energy_kwh") or 0)) for row in recent_rows]
            mean = sum(values) / len(values)
            ordered = sorted(values)
            median = ordered[len(ordered)//2] if len(ordered)%2 else (ordered[len(ordered)//2-1]+ordered[len(ordered)//2])/2
            variance = sum((value-mean)**2 for value in values)/len(values)
            stddev = variance**0.5
            cv = stddev/mean*100.0 if mean>0 else None
            strongest = max(recent_rows,key=lambda row:max(0.0,float(row.get("house_energy_kwh") or 0)))
            lowest = min(recent_rows,key=lambda row:max(0.0,float(row.get("house_energy_kwh") or 0)))
            if cv is None:
                consistency="Unclassified"
            elif cv<12.0:
                consistency="Consistent"
            elif cv<25.0:
                consistency="Variable"
            else:
                consistency="Highly variable"

            import_total=total(recent_rows,"grid_import_energy_kwh")
            solar_total=total(recent_rows,"solar_energy_kwh")
            export_total=total(recent_rows,"grid_export_energy_kwh")
            battery_discharge=total(recent_rows,"battery_discharge_energy_kwh")
            consumption_total=sum(values)
            grid_share=(import_total/consumption_total*100.0) if import_total is not None and consumption_total>0 else None
            local_coverage=(max(0.0,consumption_total-import_total)/consumption_total*100.0) if import_total is not None and consumption_total>0 else None

            summary.update({
                "available":True,
                "consumption_energy_kwh":round(consumption_total,3),
                "average_daily_consumption_kwh":round(mean,3),
                "median_daily_consumption_kwh":round(median,3),
                "standard_deviation_kwh":round(stddev,3),
                "coefficient_of_variation_percent":round(cv,1) if cv is not None else None,
                "consistency":consistency,
                "strongest_day":{"date":str(strongest.get("date") or "")[:10],"kwh":round(max(0.0,float(strongest.get("house_energy_kwh") or 0)),3)},
                "lowest_day":{"date":str(lowest.get("date") or "")[:10],"kwh":round(max(0.0,float(lowest.get("house_energy_kwh") or 0)),3)},
                "grid_import_kwh":round(import_total,3) if import_total is not None else None,
                "grid_dependence_percent":round(grid_share,1) if grid_share is not None else None,
                "local_coverage_percent":round(local_coverage,1) if local_coverage is not None else None,
                "solar_energy_kwh":round(solar_total,3) if solar_total is not None else None,
                "grid_export_energy_kwh":round(export_total,3) if export_total is not None else None,
                "battery_discharge_kwh":round(battery_discharge,3) if battery_discharge is not None else None,
            })

        trend_rows=measured[-6:]
        trend: dict[str, Any]={
            "available":False,
            "required_completed_days":6,
            "completed_day_count":len(trend_rows),
            "evidence_period":"Latest 3 completed measured consumption days compared with the previous 3",
            "evidence_boundary":"Consumption trends describe measured whole-home demand. They do not identify which load or behavior caused the change.",
        }
        if len(trend_rows)>=6:
            previous,recent=trend_rows[-6:-3],trend_rows[-3:]
            prev_avg=sum(max(0.0,float(row.get("house_energy_kwh") or 0)) for row in previous)/3
            recent_avg=sum(max(0.0,float(row.get("house_energy_kwh") or 0)) for row in recent)/3
            change=((recent_avg-prev_avg)/prev_avg*100.0) if prev_avg>0 else None

            def grid_share(source:list[dict[str,Any]])->float|None:
                home=total(source,"house_energy_kwh")
                imported=total(source,"grid_import_energy_kwh")
                return imported/home*100.0 if home and imported is not None else None

            prev_grid=grid_share(previous); recent_grid=grid_share(recent)
            grid_change=(recent_grid-prev_grid) if prev_grid is not None and recent_grid is not None else None
            direction="Stable" if change is None or abs(change)<5.0 else ("Rising" if change>0 else "Falling")
            grid_direction="Stable" if grid_change is None or abs(grid_change)<2.0 else ("Rising" if grid_change>0 else "Falling")
            if change is None:
                headline="Consumption comparison is available"
            elif direction=="Stable":
                headline="Household consumption is broadly stable"
            else:
                headline=f"Household consumption is {direction.lower()} {abs(change):.1f}%"
            grid_text="Grid-dependence change could not be measured from the available evidence."
            if grid_change is not None:
                grid_text="Grid dependence is broadly stable." if grid_direction=="Stable" else f"Grid dependence is {grid_direction.lower()} by {abs(grid_change):.1f} percentage points."
            trend.update({
                "available":True,
                "previous_avg_consumption_kwh":round(prev_avg,3),
                "recent_avg_consumption_kwh":round(recent_avg,3),
                "consumption_change_percent":round(change,1) if change is not None else None,
                "consumption_direction":direction,
                "previous_grid_dependence_percent":round(prev_grid,1) if prev_grid is not None else None,
                "recent_grid_dependence_percent":round(recent_grid,1) if recent_grid is not None else None,
                "grid_dependence_change_points":round(grid_change,1) if grid_change is not None else None,
                "grid_dependence_direction":grid_direction,
                "headline":headline,
                "interpretation":f"Average daily household consumption moved from {prev_avg:.2f} kWh to {recent_avg:.2f} kWh. {grid_text}",
            })

        pattern_rows=measured[-30:]
        pattern: dict[str, Any]={
            "available":False,
            "required_completed_days":7,
            "completed_day_count":len(pattern_rows),
            "evidence_period":"Latest up to 30 completed measured consumption days",
            "evidence_boundary":"Relative high/low demand days describe whole-home energy use only. They do not identify which appliance, behavior or external condition caused the pattern.",
        }
        if len(pattern_rows)>=7:
            values=[max(0.0,float(row.get("house_energy_kwh") or 0)) for row in pattern_rows]
            mean=sum(values)/len(values)
            high_threshold=mean*1.20
            low_threshold=mean*0.80
            high_days=[row for row in pattern_rows if max(0.0,float(row.get("house_energy_kwh") or 0))>=high_threshold]
            low_days=[row for row in pattern_rows if max(0.0,float(row.get("house_energy_kwh") or 0))<=low_threshold]
            recent7=pattern_rows[-7:]
            recent7_high=sum(1 for row in recent7 if max(0.0,float(row.get("house_energy_kwh") or 0))>=high_threshold)
            recent7_low=sum(1 for row in recent7 if max(0.0,float(row.get("house_energy_kwh") or 0))<=low_threshold)

            # Longest streaks use only consecutive measured calendar days.
            def longest_streak(source:list[dict[str,Any]], predicate)->int:
                best=cur=0
                previous_day=None
                for row in source:
                    try:
                        day=datetime.fromisoformat(str(row.get("date") or "")[:10]).date()
                    except (TypeError,ValueError):
                        day=None
                    consecutive=previous_day is not None and day is not None and (day-previous_day).days==1
                    if predicate(row):
                        cur=cur+1 if consecutive else 1
                        best=max(best,cur)
                    else:
                        cur=0
                    previous_day=day
                return best

            high_streak=longest_streak(pattern_rows,lambda row:max(0.0,float(row.get("house_energy_kwh") or 0))>=high_threshold)
            low_streak=longest_streak(pattern_rows,lambda row:max(0.0,float(row.get("house_energy_kwh") or 0))<=low_threshold)

            high_ratio=len(high_days)/len(pattern_rows)
            if high_ratio>=0.35 or recent7_high>=3:
                pressure="Elevated"
                headline="Repeated high-demand days deserve attention"
            elif high_ratio>=0.18 or recent7_high>=2:
                pressure="Moderate"
                headline="Household demand shows recurring higher-use days"
            else:
                pressure="Limited"
                headline="Recurring high-demand pressure is limited"

            interpretation=(
                f"{len(high_days)} of {len(pattern_rows)} completed measured days were at least 20% above "
                f"the evidence-window average of {mean:.2f} kWh, while {len(low_days)} day(s) were at least "
                f"20% below it. In the latest 7 completed measured days, {recent7_high} were relatively high-demand."
            )
            pattern.update({
                "available":True,
                "pressure":pressure,
                "average_consumption_kwh":round(mean,3),
                "high_demand_threshold_kwh":round(high_threshold,3),
                "low_demand_threshold_kwh":round(low_threshold,3),
                "high_demand_day_count":len(high_days),
                "low_demand_day_count":len(low_days),
                "recent7_high_demand_day_count":recent7_high,
                "recent7_low_demand_day_count":recent7_low,
                "longest_high_demand_streak_days":high_streak,
                "longest_low_demand_streak_days":low_streak,
                "headline":headline,
                "interpretation":interpretation,
                "relative_threshold_percent":20.0,
            })

        dependency_rows=[
            row for row in measured[-30:]
            if row.get("grid_import_energy_kwh") is not None
        ]
        grid_dependency: dict[str, Any]={
            "available":False,
            "required_completed_days":7,
            "completed_day_count":len(dependency_rows),
            "evidence_period":"Latest up to 30 completed measured consumption days with grid-import evidence",
            "evidence_boundary":"Grid-dependency patterns describe measured whole-home demand and imported energy. They do not identify which appliance, behavior or external condition caused grid use.",
        }
        if len(dependency_rows)>=7:
            home_values=[max(0.0,float(row.get("house_energy_kwh") or 0)) for row in dependency_rows]
            home_total=sum(home_values)
            import_values=[max(0.0,float(row.get("grid_import_energy_kwh") or 0)) for row in dependency_rows]
            import_total=sum(import_values)
            overall_share=import_total/home_total*100.0 if home_total>0 else None
            average_home=home_total/len(dependency_rows)
            high_threshold=average_home*1.20
            low_threshold=average_home*0.80

            def share(row:dict[str,Any])->float|None:
                home=max(0.0,float(row.get("house_energy_kwh") or 0))
                imported=max(0.0,float(row.get("grid_import_energy_kwh") or 0))
                return imported/home*100.0 if home>0 else None

            daily=[(row,share(row)) for row in dependency_rows]
            daily=[item for item in daily if item[1] is not None]
            grid_heavy=[item for item in daily if item[1]>=50.0]
            local_heavy=[item for item in daily if item[1]<20.0]
            high_demand_grid_heavy=[
                item for item in daily
                if max(0.0,float(item[0].get("house_energy_kwh") or 0))>=high_threshold and item[1]>=50.0
            ]
            low_demand_local_heavy=[
                item for item in daily
                if max(0.0,float(item[0].get("house_energy_kwh") or 0))<=low_threshold and item[1]<20.0
            ]
            strongest=max(
                daily,
                key=lambda item:max(0.0,float(item[0].get("grid_import_energy_kwh") or 0)),
                default=None,
            )

            recent=dependency_rows[-7:]
            recent_home=sum(max(0.0,float(row.get("house_energy_kwh") or 0)) for row in recent)
            recent_import=sum(max(0.0,float(row.get("grid_import_energy_kwh") or 0)) for row in recent)
            recent_share=recent_import/recent_home*100.0 if recent_home>0 else None

            if overall_share is None:
                profile="Unclassified"
                headline="Grid-dependency evidence is incomplete"
            elif overall_share>=50.0:
                profile="Grid dominant"
                headline="Household demand is grid dependent"
            elif overall_share>=20.0:
                profile="Mixed"
                headline="Household demand uses mixed grid and non-grid supply"
            else:
                profile="Low grid dependence"
                headline="Most measured household demand was supplied without grid import"

            interpretation=(
                f"Across {len(dependency_rows)} completed measured days, grid import supplied "
                f"{overall_share:.1f}% of measured household consumption."
            ) if overall_share is not None else "Measured grid-dependency share could not be calculated."
            if high_demand_grid_heavy:
                interpretation+=f" {len(high_demand_grid_heavy)} relatively high-demand day(s) were also grid-heavy."
            elif grid_heavy:
                interpretation+=f" {len(grid_heavy)} day(s) were grid-heavy, but none were also relatively high-demand under this window's rule."
            else:
                interpretation+=" No completed day was grid-heavy under the 50% daily-import-share rule."

            strongest_obj=None
            if strongest:
                row,day_share=strongest
                strongest_obj={
                    "date":str(row.get("date") or "")[:10],
                    "grid_import_kwh":round(max(0.0,float(row.get("grid_import_energy_kwh") or 0)),3),
                    "consumption_kwh":round(max(0.0,float(row.get("house_energy_kwh") or 0)),3),
                    "grid_share_percent":round(day_share,1),
                }

            grid_dependency.update({
                "available":True,
                "profile":profile,
                "headline":headline,
                "interpretation":interpretation,
                "consumption_energy_kwh":round(home_total,3),
                "grid_import_kwh":round(import_total,3),
                "grid_dependence_percent":round(overall_share,1) if overall_share is not None else None,
                "non_grid_coverage_percent":round(max(0.0,100.0-overall_share),1) if overall_share is not None else None,
                "grid_heavy_day_count":len(grid_heavy),
                "local_heavy_day_count":len(local_heavy),
                "high_demand_grid_heavy_day_count":len(high_demand_grid_heavy),
                "low_demand_local_heavy_day_count":len(low_demand_local_heavy),
                "recent7_grid_dependence_percent":round(recent_share,1) if recent_share is not None else None,
                "strongest_grid_import_day":strongest_obj,
                "grid_heavy_rule_percent":50.0,
                "local_heavy_rule_percent":20.0,
                "relative_demand_threshold_percent":20.0,
            })

        opportunity: dict[str, Any]={
            "available":False,
            "required_completed_days":7,
            "evidence_period":"Latest up to 30 completed measured consumption days with grid-import evidence",
            "evidence_boundary":"This is a measured whole-home planning signal. It does not identify a device-level cause, prove that flexible demand exists, or establish that shifting demand would improve cost, comfort or equipment performance.",
        }
        if grid_dependency.get("available") and pattern.get("available"):
            high_grid=max(0,int(grid_dependency.get("high_demand_grid_heavy_day_count") or 0))
            grid_heavy=max(0,int(grid_dependency.get("grid_heavy_day_count") or 0))
            recent_high=max(0,int(pattern.get("recent7_high_demand_day_count") or 0))
            dependence=grid_dependency.get("grid_dependence_percent")
            recent_dependence=grid_dependency.get("recent7_grid_dependence_percent")
            trend_available=bool(trend.get("available"))
            trend_direction=str(trend.get("consumption_direction") or "").lower()
            trend_change=trend.get("consumption_change_percent")
            recent_pressure=(
                trend_available and trend_direction=="rising"
                and trend_change is not None and float(trend_change)>=10.0
            )

            score=0
            reasons=[]
            if high_grid>=2:
                score+=2
                reasons.append(f"{high_grid} relatively high-demand day(s) were also grid-heavy")
            elif high_grid==1:
                score+=1
                reasons.append("1 relatively high-demand day was also grid-heavy")
            if recent_high>=3:
                score+=1
                reasons.append(f"{recent_high} of the latest 7 completed days were relatively high-demand")
            if recent_pressure:
                score+=1
                reasons.append(f"average daily consumption is rising by {float(trend_change):.1f}% in the recent comparison")
            if recent_dependence is not None and float(recent_dependence)>=20.0:
                score+=1
                reasons.append(f"latest-7 grid dependency is {float(recent_dependence):.1f}%")

            if score>=4:
                signal="Strong"
                headline="Measured demand pressure deserves planning attention"
            elif score>=2:
                signal="Moderate"
                headline="Measured demand patterns show a planning opportunity"
            else:
                signal="Limited"
                headline="No strong consumption planning opportunity is established"

            if reasons:
                interpretation="; ".join(reasons[:3])+"."
            else:
                interpretation="Completed measured demand does not currently show a strong combination of repeated high demand and grid dependency."
            interpretation+=" Zeus may use this measured pattern to prioritize recommendation-only ideas without assuming any specific load is flexible."

            opportunity.update({
                "available":True,
                "signal":signal,
                "score":score,
                "headline":headline,
                "interpretation":interpretation,
                "high_demand_grid_heavy_day_count":high_grid,
                "grid_heavy_day_count":grid_heavy,
                "recent7_high_demand_day_count":recent_high,
                "grid_dependence_percent":dependence,
                "recent7_grid_dependence_percent":recent_dependence,
                "recent_demand_pressure":recent_pressure,
                "recent_consumption_change_percent":round(float(trend_change),1) if trend_change is not None else None,
                "planning_note":"Zeus may use this measured whole-home pattern to prioritize recommendation-only ideas. It does not control equipment and does not assume that any specific load can be shifted.",
            })

        flexibility: dict[str, Any]={
            "available":False,
            "required_completed_days":7,
            "evidence_period":"Latest up to 30 completed measured consumption days with grid-import evidence",
            "evidence_boundary":"Flexibility Intelligence describes measured whole-home demand conditions that may deserve planning review. It does not identify flexible appliances, prove that demand can be shifted, or establish that shifting demand would improve cost, comfort or equipment performance.",
        }
        if pattern.get("available") and grid_dependency.get("available"):
            high_days=max(0,int(pattern.get("high_demand_day_count") or 0))
            low_days=max(0,int(pattern.get("low_demand_day_count") or 0))
            recent_high=max(0,int(pattern.get("recent7_high_demand_day_count") or 0))
            high_grid=max(0,int(grid_dependency.get("high_demand_grid_heavy_day_count") or 0))
            grid_heavy=max(0,int(grid_dependency.get("grid_heavy_day_count") or 0))
            dependence=grid_dependency.get("grid_dependence_percent")
            recent_dependence=grid_dependency.get("recent7_grid_dependence_percent")
            variability=summary.get("coefficient_of_variation_percent")
            trend_direction=str(trend.get("consumption_direction") or "").lower()
            trend_change=trend.get("consumption_change_percent")

            # This is deliberately an evidence-of-opportunity classification, not a claim
            # that any appliance is controllable or that load shifting will succeed.
            score=0
            signals=[]
            if high_days>=5:
                score+=1
                signals.append(f"{high_days} relatively high-demand day(s) occurred in the evidence window")
            if low_days>=5:
                score+=1
                signals.append(f"{low_days} relatively low-demand day(s) show that whole-home demand varied materially between days")
            if variability is not None and float(variability)>=25.0:
                score+=1
                signals.append(f"whole-home demand variability is {float(variability):.1f}%")
            if high_grid>=2:
                score+=2
                signals.append(f"{high_grid} relatively high-demand day(s) were also grid-heavy")
            elif high_grid==1:
                score+=1
                signals.append("1 relatively high-demand day was also grid-heavy")
            if recent_high>=3:
                score+=1
                signals.append(f"{recent_high} of the latest 7 completed days were relatively high-demand")
            if trend_direction=="rising" and trend_change is not None and float(trend_change)>=10.0:
                score+=1
                signals.append(f"recent average daily consumption is rising by {float(trend_change):.1f}%")

            if score>=5:
                signal="Strong"
                headline="Measured demand conditions deserve flexibility planning review"
            elif score>=3:
                signal="Moderate"
                headline="Measured demand conditions show possible flexibility"
            else:
                signal="Limited"
                headline="No strong flexibility signal is established"

            if signals:
                interpretation="; ".join(signals[:3])+"."
            else:
                interpretation="Completed measured demand does not currently show a strong combination of variability, repeated high demand and grid-heavy overlap."
            interpretation+=" This is evidence for recommendation planning only; it does not prove that any specific load can be shifted."

            flexibility.update({
                "available":True,
                "signal":signal,
                "score":score,
                "headline":headline,
                "interpretation":interpretation,
                "high_demand_day_count":high_days,
                "low_demand_day_count":low_days,
                "recent7_high_demand_day_count":recent_high,
                "high_demand_grid_heavy_day_count":high_grid,
                "grid_heavy_day_count":grid_heavy,
                "variability_percent":round(float(variability),1) if variability is not None else None,
                "grid_dependence_percent":round(float(dependence),1) if dependence is not None else None,
                "recent7_grid_dependence_percent":round(float(recent_dependence),1) if recent_dependence is not None else None,
                "planning_note":"Zeus may use these measured whole-home conditions to prioritize recommendation-only flexibility ideas. No appliance is assumed flexible and Zeus does not control equipment.",
            })

        timing_rows=list(getattr(self, "_ha_consumption_hourly", []) or [])
        timing_days=sorted({
            str(row.get("start") or "")[:10]
            for row in timing_rows
            if row.get("house_energy_kwh") is not None and row.get("start")
        })
        timing: dict[str, Any]={
            "available":False,
            "required_completed_days":7,
            "completed_day_count":len(timing_days),
            "hour_count":len(timing_rows),
            "evidence_period":"Latest up to 30 completed days of canonical hourly consumption statistics",
            "evidence_boundary":"Timing Intelligence describes when measured whole-home energy was consumed. It does not identify which appliance caused demand, prove that a load is flexible, or establish that moving demand to another time would improve cost, comfort or equipment performance.",
            "source":dict(getattr(self, "_ha_consumption_hourly_status", {}) or {}).get("source"),
        }
        if len(timing_days)>=7 and timing_rows:
            windows={
                "Night · 00–06":{"start":0,"end":6,"house":0.0,"grid":0.0,"solar":0.0,"hours":0},
                "Morning · 06–12":{"start":6,"end":12,"house":0.0,"grid":0.0,"solar":0.0,"hours":0},
                "Afternoon · 12–18":{"start":12,"end":18,"house":0.0,"grid":0.0,"solar":0.0,"hours":0},
                "Evening · 18–24":{"start":18,"end":24,"house":0.0,"grid":0.0,"solar":0.0,"hours":0},
            }
            total_house=0.0
            solar_active_house=0.0
            solar_active_hours=0
            for row in timing_rows:
                try:
                    stamp=datetime.fromisoformat(str(row.get("start") or ""))
                    hour=stamp.hour
                except (TypeError,ValueError):
                    continue
                house=max(0.0,float(row.get("house_energy_kwh") or 0))
                grid=max(0.0,float(row.get("grid_import_energy_kwh") or 0)) if row.get("grid_import_energy_kwh") is not None else None
                solar=max(0.0,float(row.get("solar_energy_kwh") or 0)) if row.get("solar_energy_kwh") is not None else None
                total_house+=house
                for label,data in windows.items():
                    if data["start"]<=hour<data["end"]:
                        data["house"]+=house
                        if grid is not None:
                            data["grid"]+=grid
                        if solar is not None:
                            data["solar"]+=solar
                        data["hours"]+=1
                        break
                if solar is not None and solar>0.05:
                    solar_active_house+=house
                    solar_active_hours+=1

            window_rows=[]
            for label,data in windows.items():
                share=(data["house"]/total_house*100.0) if total_house>0 else None
                grid_ratio=(data["grid"]/data["house"]*100.0) if data["house"]>0 and data["grid"]>=0 else None
                window_rows.append({
                    "label":label,
                    "consumption_kwh":round(data["house"],3),
                    "consumption_share_percent":round(share,1) if share is not None else None,
                    "grid_import_kwh":round(data["grid"],3),
                    "grid_import_ratio_percent":round(grid_ratio,1) if grid_ratio is not None else None,
                    "sample_hour_count":data["hours"],
                })

            peak=max(window_rows,key=lambda row:row["consumption_kwh"])
            lowest=min(window_rows,key=lambda row:row["consumption_kwh"])
            evening=next(row for row in window_rows if row["label"].startswith("Evening"))
            solar_active_share=(solar_active_house/total_house*100.0) if total_house>0 and solar_active_hours else None

            peak_share=float(peak.get("consumption_share_percent") or 0)
            if peak_share>=35.0:
                profile=f"{peak['label'].split(' · ')[0]} concentrated"
            elif max(float(row.get("consumption_share_percent") or 0) for row in window_rows)<=30.0:
                profile="Balanced across the day"
            else:
                profile=f"{peak['label'].split(' · ')[0]} weighted"

            timing.update({
                "available":True,
                "profile":profile,
                "headline":f"Household demand is {profile.lower()}",
                "interpretation":(
                    f"{peak['label']} carried the largest measured share of household consumption at "
                    f"{peak_share:.1f}%, while {lowest['label']} carried the smallest share at "
                    f"{float(lowest.get('consumption_share_percent') or 0):.1f}%."
                ),
                "total_consumption_kwh":round(total_house,3),
                "peak_window":peak,
                "lowest_window":lowest,
                "evening_consumption_share_percent":evening.get("consumption_share_percent"),
                "solar_active_consumption_share_percent":round(solar_active_share,1) if solar_active_share is not None else None,
                "solar_active_hour_count":solar_active_hours,
                "windows":window_rows,
                "timing_rule":"Night 00–06 · Morning 06–12 · Afternoon 12–18 · Evening 18–24, using local completed-hour energy statistics.",
            })

        alignment_rows=[
            row for row in timing_rows
            if row.get("house_energy_kwh") is not None and row.get("solar_energy_kwh") is not None
        ]
        alignment_days=sorted({
            str(row.get("start") or "")[:10]
            for row in alignment_rows
            if row.get("start")
        })
        solar_alignment: dict[str, Any]={
            "available":False,
            "required_completed_days":7,
            "completed_day_count":len(alignment_days),
            "hour_count":len(alignment_rows),
            "evidence_period":"Latest up to 30 completed days with canonical hourly household-consumption and solar-production evidence",
            "evidence_boundary":"Solar Alignment Intelligence measures temporal overlap between whole-home demand and solar production. It does not prove that solar directly supplied that demand, identify which appliance used energy, prove that a load is flexible, or establish that moving demand would improve cost, comfort or equipment performance.",
            "source":dict(getattr(self, "_ha_consumption_hourly_status", {}) or {}).get("source"),
        }
        if len(alignment_days)>=7 and alignment_rows:
            total_house=0.0
            solar_active_house=0.0
            non_solar_house=0.0
            concurrent_upper_bound=0.0
            solar_total=0.0
            solar_active_hours=0
            non_solar_hours=0

            for row in alignment_rows:
                house=max(0.0,float(row.get("house_energy_kwh") or 0))
                solar=max(0.0,float(row.get("solar_energy_kwh") or 0))
                total_house+=house
                solar_total+=solar
                concurrent_upper_bound+=min(house,solar)
                if solar>0.05:
                    solar_active_house+=house
                    solar_active_hours+=1
                else:
                    non_solar_house+=house
                    non_solar_hours+=1

            solar_active_share=(solar_active_house/total_house*100.0) if total_house>0 else None
            non_solar_share=(non_solar_house/total_house*100.0) if total_house>0 else None
            concurrent_upper_share=(concurrent_upper_bound/total_house*100.0) if total_house>0 else None

            if solar_active_share is None:
                profile="Unclassified"
                headline="Solar alignment evidence is incomplete"
            elif solar_active_share>=65.0:
                profile="Strongly aligned"
                headline="Most household demand occurs during solar-producing hours"
            elif solar_active_share>=40.0:
                profile="Partly aligned"
                headline="Household demand is partly aligned with solar-producing hours"
            else:
                profile="Weakly aligned"
                headline="Most household demand occurs outside solar-producing hours"

            interpretation=(
                f"{solar_active_share:.1f}% of measured household consumption occurred during hours with measured solar production, "
                f"while {non_solar_share:.1f}% occurred outside those hours."
            ) if solar_active_share is not None and non_solar_share is not None else "Measured solar-alignment shares are unavailable."
            if concurrent_upper_share is not None:
                interpretation+=(
                    f" Concurrent measured solar production was large enough to cover at most {concurrent_upper_share:.1f}% "
                    "of household demand on an hourly-energy basis; this is an upper bound, not measured direct solar self-consumption."
                )

            solar_alignment.update({
                "available":True,
                "profile":profile,
                "headline":headline,
                "interpretation":interpretation,
                "consumption_energy_kwh":round(total_house,3),
                "solar_energy_kwh":round(solar_total,3),
                "solar_active_consumption_kwh":round(solar_active_house,3),
                "non_solar_consumption_kwh":round(non_solar_house,3),
                "solar_active_consumption_share_percent":round(solar_active_share,1) if solar_active_share is not None else None,
                "non_solar_consumption_share_percent":round(non_solar_share,1) if non_solar_share is not None else None,
                "concurrent_solar_upper_bound_kwh":round(concurrent_upper_bound,3),
                "concurrent_solar_upper_bound_percent":round(concurrent_upper_share,1) if concurrent_upper_share is not None else None,
                "solar_active_hour_count":solar_active_hours,
                "non_solar_hour_count":non_solar_hours,
                "solar_active_rule":"An hour is solar-active when canonical measured solar production exceeds 0.05 kWh.",
                "upper_bound_rule":"Concurrent solar upper bound = sum of min(hourly household consumption, hourly solar production). It does not measure direct solar self-consumption or battery routing.",
            })

        solar_opportunity_rows=[
            row for row in timing_rows
            if row.get("house_energy_kwh") is not None
            and row.get("solar_energy_kwh") is not None
            and row.get("grid_export_energy_kwh") is not None
        ]
        solar_opportunity_days=sorted({
            str(row.get("start") or "")[:10]
            for row in solar_opportunity_rows
            if row.get("start")
        })
        solar_opportunity: dict[str, Any]={
            "available":False,
            "required_completed_days":7,
            "completed_day_count":len(solar_opportunity_days),
            "hour_count":len(solar_opportunity_rows),
            "evidence_period":"Latest up to 30 completed days with canonical hourly household-consumption, solar-production and grid-export evidence",
            "evidence_boundary":"Consumption Solar Opportunity Intelligence identifies measured timing conditions that may deserve planning review. It does not prove that any load can be shifted, that exported energy would have supplied that load, or that changing timing would improve cost, comfort or equipment performance.",
            "source":dict(getattr(self, "_ha_consumption_hourly_status", {}) or {}).get("source"),
        }
        if len(solar_opportunity_days)>=7 and solar_opportunity_rows:
            house_total=0.0
            export_total=0.0
            off_solar_house=0.0
            export_active_house=0.0
            export_active_hours=0
            solar_active_hours=0

            for row in solar_opportunity_rows:
                house=max(0.0,float(row.get("house_energy_kwh") or 0))
                solar=max(0.0,float(row.get("solar_energy_kwh") or 0))
                exported=max(0.0,float(row.get("grid_export_energy_kwh") or 0))
                house_total+=house
                export_total+=exported
                if solar>0.05:
                    solar_active_hours+=1
                else:
                    off_solar_house+=house
                if exported>0.05:
                    export_active_hours+=1
                    export_active_house+=house

            off_solar_share=(off_solar_house/house_total*100.0) if house_total>0 else None
            export_active_demand_share=(export_active_house/house_total*100.0) if house_total>0 else None
            review_ceiling=min(export_total,off_solar_house)
            review_ceiling_share=(review_ceiling/house_total*100.0) if house_total>0 else None

            score=0
            reasons=[]
            if export_total>=10.0:
                score+=1
                reasons.append(f"{export_total:.2f} kWh of grid export was measured in the completed-hour evidence")
            if off_solar_share is not None and off_solar_share>=25.0:
                score+=2
                reasons.append(f"{off_solar_share:.1f}% of household demand occurred outside solar-active hours")
            elif off_solar_share is not None and off_solar_share>=10.0:
                score+=1
                reasons.append(f"{off_solar_share:.1f}% of household demand occurred outside solar-active hours")
            if export_active_hours>=24:
                score+=1
                reasons.append(f"grid export occurred in {export_active_hours} completed hour(s)")
            if review_ceiling>=10.0:
                score+=1

            if score>=4:
                signal="Strong"
                headline="Measured solar-export and demand timing deserve planning attention"
            elif score>=2:
                signal="Moderate"
                headline="Measured timing shows a solar-consumption planning opportunity"
            else:
                signal="Limited"
                headline="No strong solar-timing opportunity is established"

            interpretation="; ".join(reasons[:3])+"." if reasons else "The completed-hour evidence does not currently show a strong combination of export and demand outside solar-active hours."
            interpretation+=(
                f" The energy-volume review ceiling is {review_ceiling:.2f} kWh, calculated as the smaller of measured export and off-solar household demand. "
                "This is only a planning ceiling and is not shiftable energy, savings, or proven recoverable solar."
            )

            solar_opportunity.update({
                "available":True,
                "signal":signal,
                "score":score,
                "headline":headline,
                "interpretation":interpretation,
                "grid_export_kwh":round(export_total,3),
                "off_solar_consumption_kwh":round(off_solar_house,3),
                "off_solar_consumption_share_percent":round(off_solar_share,1) if off_solar_share is not None else None,
                "export_active_consumption_kwh":round(export_active_house,3),
                "export_active_consumption_share_percent":round(export_active_demand_share,1) if export_active_demand_share is not None else None,
                "export_active_hour_count":export_active_hours,
                "solar_active_hour_count":solar_active_hours,
                "energy_volume_review_ceiling_kwh":round(review_ceiling,3),
                "energy_volume_review_ceiling_percent":round(review_ceiling_share,1) if review_ceiling_share is not None else None,
                "planning_note":"Zeus may use this measured timing pattern to prioritize recommendation-only ideas. The review ceiling does not assume any appliance is flexible and Zeus does not control equipment.",
                "review_ceiling_rule":"Energy-volume review ceiling = min(total measured grid export, household consumption outside solar-active hours) across the same completed-hour evidence window. It is not a dispatch simulation or savings estimate.",
            })

        battery_alignment_rows=[
            row for row in timing_rows
            if row.get("house_energy_kwh") is not None
            and row.get("battery_discharge_energy_kwh") is not None
        ]
        battery_alignment_days=sorted({
            str(row.get("start") or "")[:10]
            for row in battery_alignment_rows
            if row.get("start")
        })
        battery_alignment: dict[str, Any]={
            "available":False,
            "required_completed_days":7,
            "completed_day_count":len(battery_alignment_days),
            "evidence_period":"Latest up to 30 completed days with canonical hourly household-consumption and battery-discharge evidence",
            "evidence_boundary":"Battery Alignment Intelligence measures temporal overlap between whole-home demand and battery discharge. It does not prove that battery energy directly supplied a particular load, identify which appliance used energy, or establish battery efficiency, health or optimal dispatch.",
        }
        if len(battery_alignment_days)>=7 and battery_alignment_rows:
            house_total=0.0
            discharge_total=0.0
            discharge_active_house=0.0
            non_discharge_house=0.0
            concurrent_upper_bound=0.0
            discharge_active_hours=0

            for row in battery_alignment_rows:
                house=max(0.0,float(row.get("house_energy_kwh") or 0))
                discharge=max(0.0,float(row.get("battery_discharge_energy_kwh") or 0))
                house_total+=house
                discharge_total+=discharge
                concurrent_upper_bound+=min(house,discharge)
                if discharge>0.05:
                    discharge_active_house+=house
                    discharge_active_hours+=1
                else:
                    non_discharge_house+=house

            active_share=(discharge_active_house/house_total*100.0) if house_total>0 else None
            inactive_share=(non_discharge_house/house_total*100.0) if house_total>0 else None
            upper_share=(concurrent_upper_bound/house_total*100.0) if house_total>0 else None

            if active_share is None:
                profile="Unclassified"
                headline="Battery alignment evidence is incomplete"
            elif active_share>=65.0:
                profile="Strongly aligned"
                headline="Most household demand occurs during battery-discharge hours"
            elif active_share>=35.0:
                profile="Partly aligned"
                headline="Household demand is partly aligned with battery-discharge hours"
            else:
                profile="Weakly aligned"
                headline="Most household demand occurs outside battery-discharge hours"

            interpretation=(
                f"{active_share:.1f}% of measured household consumption occurred during hours with measured battery discharge, "
                f"while {inactive_share:.1f}% occurred outside those hours. "
                f"Concurrent measured battery discharge was large enough to cover at most {upper_share:.1f}% of household demand "
                "on an hourly-energy basis; this is an upper bound, not measured direct battery supply."
            )

            battery_alignment.update({
                "available":True,
                "profile":profile,
                "headline":headline,
                "interpretation":interpretation,
                "battery_discharge_kwh":round(discharge_total,3),
                "discharge_active_consumption_kwh":round(discharge_active_house,3),
                "discharge_active_consumption_share_percent":round(active_share,1),
                "non_discharge_consumption_share_percent":round(inactive_share,1),
                "concurrent_battery_upper_bound_kwh":round(concurrent_upper_bound,3),
                "concurrent_battery_upper_bound_percent":round(upper_share,1),
                "discharge_active_hour_count":discharge_active_hours,
                "discharge_active_rule":"An hour is battery-discharge-active when canonical measured battery discharge exceeds 0.05 kWh.",
                "upper_bound_rule":"Concurrent battery upper bound = sum of min(hourly household consumption, hourly battery discharge). It is not direct battery-to-load attribution.",
            })

        battery_opportunity_rows=[
            row for row in timing_rows
            if row.get("house_energy_kwh") is not None
            and row.get("grid_import_energy_kwh") is not None
            and row.get("battery_discharge_energy_kwh") is not None
        ]
        battery_opportunity_days=sorted({
            str(row.get("start") or "")[:10]
            for row in battery_opportunity_rows
            if row.get("start")
        })
        battery_opportunity: dict[str, Any]={
            "available":False,
            "completed_day_count":len(battery_opportunity_days),
            "evidence_period":"Latest up to 30 completed days of hourly consumption, grid-import and battery-discharge evidence",
            "evidence_boundary":"Grid import outside discharge-active hours is a review condition only. It does not prove battery SOC, reserve or capacity was available, and it is not a dispatch or savings simulation.",
        }
        if len(battery_opportunity_days)>=7 and battery_opportunity_rows:
            import_total=0.0
            import_outside_discharge=0.0
            import_during_discharge=0.0
            outside_hours=0
            discharge_hours=0
            for row in battery_opportunity_rows:
                imported=max(0.0,float(row.get("grid_import_energy_kwh") or 0))
                discharge=max(0.0,float(row.get("battery_discharge_energy_kwh") or 0))
                import_total+=imported
                if discharge>0.05:
                    discharge_hours+=1
                    import_during_discharge+=imported
                else:
                    import_outside_discharge+=imported
                    if imported>0.05:
                        outside_hours+=1

            outside_share=(import_outside_discharge/import_total*100.0) if import_total>0 else None
            if outside_share is not None and import_outside_discharge>=10.0 and outside_share>=50.0:
                signal="Strong"
                headline="Grid import outside battery-discharge hours deserves planning review"
            elif outside_share is not None and import_outside_discharge>=3.0 and outside_share>=20.0:
                signal="Moderate"
                headline="Measured battery timing shows a planning opportunity"
            else:
                signal="Limited"
                headline="No strong battery-timing opportunity is established"

            interpretation=(
                f"{import_outside_discharge:.2f} kWh of measured grid import occurred outside battery-discharge-active hours, "
                f"representing {outside_share:.1f}% of measured grid import in this completed-hour evidence window."
                if outside_share is not None else
                "Measured grid-import timing could not be classified."
            )
            interpretation+=" This identifies a review condition only; Zeus does not infer that the battery could or should have discharged in those hours."

            battery_opportunity.update({
                "available":True,
                "signal":signal,
                "headline":headline,
                "interpretation":interpretation,
                "grid_import_kwh":round(import_total,3),
                "grid_import_outside_discharge_kwh":round(import_outside_discharge,3),
                "grid_import_outside_discharge_percent":round(outside_share,1) if outside_share is not None else None,
                "grid_import_outside_discharge_hour_count":outside_hours,
                "battery_discharge_active_hour_count":discharge_hours,
                "planning_note":"Recommendation-only. Battery SOC, reserve, power limits, tariffs and backup needs are not assumed.",
            })

        return {
            "status":(self.last or {}).get("status"),
            "summary":summary,
            "trend":trend,
            "pattern":pattern,
            "grid_dependency":grid_dependency,
            "opportunity":opportunity,
            "flexibility":flexibility,
            "timing":timing,
            "solar_alignment":solar_alignment,
            "solar_opportunity":solar_opportunity,
            "battery_alignment":battery_alignment,
            "battery_opportunity":battery_opportunity,
            "current_partial_day_excluded":True,
            "missing_evidence_is_not_zero":True,
            "source":"canonical_daily_history",
            "recorder_safe":True,
        }

    def recorder_consumption_battery_dependency_evidence(self)->dict[str,Any]:
        rows=[
            row for row in list(getattr(self,"_ha_consumption_hourly",[]) or [])
            if row.get("house_energy_kwh") is not None
            and row.get("battery_discharge_energy_kwh") is not None
        ]
        days=sorted({str(row.get("start") or "")[:10] for row in rows if row.get("start")})
        base={
            "available":False,
            "completed_day_count":len(days),
            "required_completed_days":7,
            "evidence_period":"Latest up to 30 completed days with hourly household-consumption and battery-discharge evidence",
            "evidence_boundary":"Battery Dependency Intelligence describes measured battery participation in household-demand timing. It does not prove direct battery-to-load supply, required battery use, battery health or optimal dispatch.",
        }
        if len(days)<7 or not rows:
            return base

        house_total=0.0
        discharge_total=0.0
        discharge_active_house=0.0
        overlap_upper=0.0
        active_hours=0

        for row in rows:
            house=max(0.0,float(row.get("house_energy_kwh") or 0))
            discharge=max(0.0,float(row.get("battery_discharge_energy_kwh") or 0))
            house_total+=house
            discharge_total+=discharge
            overlap_upper+=min(house,discharge)
            if discharge>0.05:
                active_hours+=1
                discharge_active_house+=house

        active_share=(discharge_active_house/house_total*100.0) if house_total>0 else 0.0
        upper_share=(overlap_upper/house_total*100.0) if house_total>0 else 0.0
        discharge_ratio=(discharge_total/house_total*100.0) if house_total>0 else 0.0

        if upper_share>=50.0:
            profile="High participation"
            headline="Battery discharge strongly overlaps household demand"
        elif upper_share>=20.0:
            profile="Moderate participation"
            headline="Battery discharge materially participates in household-demand timing"
        else:
            profile="Low participation"
            headline="Household demand shows limited measured battery-discharge participation"

        return {
            **base,
            "available":True,
            "profile":profile,
            "headline":headline,
            "interpretation":(
                f"Battery discharge was active during hours containing {active_share:.1f}% of measured household consumption. "
                f"The concurrent hourly-energy overlap upper bound was {upper_share:.1f}% of household demand."
            ),
            "battery_discharge_kwh":round(discharge_total,3),
            "battery_discharge_to_consumption_ratio_percent":round(discharge_ratio,1),
            "demand_in_discharge_active_hours_percent":round(active_share,1),
            "concurrent_battery_upper_bound_percent":round(upper_share,1),
            "battery_discharge_active_hour_count":active_hours,
            "rule":"Dependency here means measured battery participation in demand timing, not direct supply attribution.",
        }

    def recorder_consumption_battery_timing_evidence(self)->dict[str,Any]:
        rows=[
            row for row in list(getattr(self,"_ha_consumption_hourly",[]) or [])
            if row.get("house_energy_kwh") is not None
            and row.get("battery_discharge_energy_kwh") is not None
        ]
        days=sorted({str(row.get("start") or "")[:10] for row in rows if row.get("start")})
        base={
            "available":False,
            "completed_day_count":len(days),
            "required_completed_days":7,
            "evidence_period":"Latest up to 30 completed days with hourly household-consumption and battery-discharge evidence",
            "evidence_boundary":"Battery Timing Intelligence describes when measured battery discharge overlaps household demand. It does not prove direct battery-to-load supply, battery necessity, health, efficiency or optimal dispatch.",
        }
        if len(days)<7 or not rows:
            return base

        windows={
            "Night · 00–06":{"start":0,"end":6,"discharge":0.0,"house":0.0,"overlap":0.0,"active_hours":0},
            "Morning · 06–12":{"start":6,"end":12,"discharge":0.0,"house":0.0,"overlap":0.0,"active_hours":0},
            "Afternoon · 12–18":{"start":12,"end":18,"discharge":0.0,"house":0.0,"overlap":0.0,"active_hours":0},
            "Evening · 18–24":{"start":18,"end":24,"discharge":0.0,"house":0.0,"overlap":0.0,"active_hours":0},
        }
        total_overlap=0.0
        total_discharge=0.0

        for row in rows:
            try:
                stamp=datetime.fromisoformat(str(row.get("start") or ""))
                hour=stamp.hour
            except (TypeError,ValueError):
                continue
            house=max(0.0,float(row.get("house_energy_kwh") or 0))
            discharge=max(0.0,float(row.get("battery_discharge_energy_kwh") or 0))
            overlap=min(house,discharge)
            total_overlap+=overlap
            total_discharge+=discharge
            for data in windows.values():
                if data["start"]<=hour<data["end"]:
                    data["house"]+=house
                    data["discharge"]+=discharge
                    data["overlap"]+=overlap
                    if discharge>0.05:
                        data["active_hours"]+=1
                    break

        window_rows=[]
        for label,data in windows.items():
            overlap_share=(data["overlap"]/total_overlap*100.0) if total_overlap>0 else 0.0
            demand_overlap_share=(data["overlap"]/data["house"]*100.0) if data["house"]>0 else 0.0
            window_rows.append({
                "label":label,
                "battery_discharge_kwh":round(data["discharge"],3),
                "concurrent_overlap_upper_bound_kwh":round(data["overlap"],3),
                "overlap_distribution_percent":round(overlap_share,1),
                "window_demand_overlap_upper_bound_percent":round(demand_overlap_share,1),
                "discharge_active_hour_count":data["active_hours"],
            })

        strongest=max(window_rows,key=lambda row:row["concurrent_overlap_upper_bound_kwh"])
        weakest=min(window_rows,key=lambda row:row["concurrent_overlap_upper_bound_kwh"])
        strongest_share=float(strongest.get("overlap_distribution_percent") or 0)
        if total_overlap<=0.05:
            profile="No material overlap"
            headline="No material battery-discharge timing overlap is established"
        elif strongest_share>=50.0:
            profile=f"{strongest['label'].split(' · ')[0]} concentrated"
            headline=f"Battery-discharge overlap is concentrated in the {strongest['label'].split(' · ')[0].lower()}"
        elif strongest_share>=35.0:
            profile=f"{strongest['label'].split(' · ')[0]} weighted"
            headline=f"Battery-discharge overlap is weighted toward the {strongest['label'].split(' · ')[0].lower()}"
        else:
            profile="Distributed"
            headline="Battery-discharge overlap is distributed across the day"

        return {
            **base,
            "available":True,
            "profile":profile,
            "headline":headline,
            "interpretation":(
                f"{strongest['label']} contained the largest share of concurrent hourly battery/demand overlap at "
                f"{strongest_share:.1f}%, while {weakest['label']} contained the smallest share at "
                f"{float(weakest.get('overlap_distribution_percent') or 0):.1f}%."
            ),
            "battery_discharge_kwh":round(total_discharge,3),
            "concurrent_overlap_upper_bound_kwh":round(total_overlap,3),
            "strongest_window":strongest,
            "weakest_window":weakest,
            "windows":window_rows,
            "timing_rule":"Night 00–06 · Morning 06–12 · Afternoon 12–18 · Evening 18–24, using local completed-hour energy statistics.",
            "upper_bound_rule":"Concurrent overlap = min(hourly household consumption, hourly battery discharge). It is not direct battery-to-load attribution.",
        }

    def recorder_consumption_battery_coverage_evidence(self)->dict[str,Any]:
        rows=[
            row for row in list(getattr(self,"_ha_consumption_hourly",[]) or [])
            if row.get("house_energy_kwh") is not None
            and row.get("battery_discharge_energy_kwh") is not None
            and row.get("start")
        ]
        days=sorted({str(row.get("start") or "")[:10] for row in rows})
        base={
            "available":False,
            "completed_day_count":len(days),
            "required_completed_days":7,
            "evidence_period":"Latest up to 30 completed days with hourly household-consumption and battery-discharge evidence",
            "evidence_boundary":"Battery Coverage Intelligence describes how consistently battery-discharge activity overlaps measured household-demand hours. It does not prove direct battery-to-load supply, required battery support, battery health, efficiency or optimal dispatch.",
        }
        if len(days)<7 or not rows:
            return base

        demand_threshold=0.05
        discharge_threshold=0.05
        demand_hours=0
        covered_hours=0
        uncovered_hours=0
        daily:dict[str,dict[str,int]]={}

        for row in rows:
            day=str(row.get("start") or "")[:10]
            house=max(0.0,float(row.get("house_energy_kwh") or 0))
            discharge=max(0.0,float(row.get("battery_discharge_energy_kwh") or 0))
            if house<=demand_threshold:
                continue
            demand_hours+=1
            target=daily.setdefault(day,{"demand":0,"covered":0})
            target["demand"]+=1
            if discharge>discharge_threshold:
                covered_hours+=1
                target["covered"]+=1
            else:
                uncovered_hours+=1

        if demand_hours<=0:
            return base

        coverage_percent=covered_hours/demand_hours*100.0
        daily_rows=[]
        for day,data in sorted(daily.items()):
            if data["demand"]<=0:
                continue
            pct=data["covered"]/data["demand"]*100.0
            daily_rows.append({
                "date":day,
                "coverage_percent":round(pct,1),
                "covered_demand_hour_count":data["covered"],
                "demand_hour_count":data["demand"],
            })

        if not daily_rows:
            return base

        strongest=max(daily_rows,key=lambda row:row["coverage_percent"])
        weakest=min(daily_rows,key=lambda row:row["coverage_percent"])
        values=[float(row["coverage_percent"]) for row in daily_rows]
        average=sum(values)/len(values)
        variance=sum((value-average)**2 for value in values)/len(values)
        stddev=variance**0.5

        if coverage_percent>=70.0:
            profile="High coverage"
            headline="Battery discharge overlaps most measured demand hours"
        elif coverage_percent>=35.0:
            profile="Moderate coverage"
            headline="Battery discharge overlaps a material share of measured demand hours"
        else:
            profile="Low coverage"
            headline="Most measured demand hours occur without battery discharge"

        if stddev<=10.0:
            consistency="Consistent"
        elif stddev<=20.0:
            consistency="Mixed"
        else:
            consistency="Variable"

        return {
            **base,
            "available":True,
            "profile":profile,
            "headline":headline,
            "interpretation":(
                f"Battery discharge overlapped {covered_hours} of {demand_hours} measured demand-active hour(s), "
                f"or {coverage_percent:.1f}%. Daily coverage ranged from {weakest['coverage_percent']:.1f}% "
                f"to {strongest['coverage_percent']:.1f}% across completed days."
            ),
            "coverage_percent":round(coverage_percent,1),
            "covered_demand_hour_count":covered_hours,
            "uncovered_demand_hour_count":uncovered_hours,
            "demand_hour_count":demand_hours,
            "consistency":consistency,
            "daily_coverage_stddev_points":round(stddev,1),
            "strongest_day":strongest,
            "weakest_day":weakest,
            "coverage_rule":"A demand hour requires household consumption > 0.05 kWh; it is coverage-active when battery discharge also exceeds 0.05 kWh in that hour.",
            "consistency_rule":"Consistency classifies the completed-day variation in hourly battery/demand overlap coverage; it is not a reliability or availability rating.",
        }

    def completed_comparison_measurements(self) -> list[dict[str, Any]]:
        """Internal completed history for evidence consumers, separate from energy totals."""
        return self._comparison_measurements

    def summary(self) -> dict[str, Any]:
        return self.last


class ForecastEngine:
    """Predictive, recommendation-only energy forecast engine.

    Uses local historical hourly profiles, configured weather context, live battery
    state and registry metadata. It never calls services or controls devices.
    """

    def __init__(self, event_bus, data_lake, energy_flow, weather=None) -> None:
        self.event_bus = event_bus
        self.data_lake = data_lake
        self.energy_flow = energy_flow
        self.weather = weather
        # Core is attached after all engines are constructed.  This avoids a
        # constructor cycle while allowing the forecast engine to consume the
        # validated planning-learning and forward-trust evidence from the
        # previous decision refresh.
        self.core = None
        self.last = {"status": "Waiting", "summary": "Collecting forecast history."}

    @staticmethod
    def _number(value, default=0.0):
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    def _adaptive_solar_correction(self) -> dict[str, Any]:
        """Return a bounded learned solar correction from completed evidence.

        Planning remains the owner of the historical comparison evidence.  A fully
        reusable Planning lesson may use the existing +/-15% guardrail.  Before that
        point, Zeus may apply only a deliberately smaller provisional correction when
        there is substantial, directionally consistent history.  This adjusts forecast
        math only; it does not grant or change any Smart Control execution permission.
        """
        result = {
            "status": "Collecting",
            "applied": False,
            "recommended_correction_percent": 0.0,
            "applied_correction_percent": 0.0,
            "correction_factor": 1.0,
            "completed_comparisons": 0,
            "effective_evidence": 0.0,
            "direction_consistency_percent": None,
            "learning_confidence_percent": 0.0,
            "forecast_trust_percent": None,
            "forward_matches": 0,
            "bias_direction": "Collecting",
            "average_bias_percent": None,
            "reason": "Zeus is collecting completed forecast comparisons before applying learned correction.",
            "guardrail_percent": 15.0,
            "provisional_guardrail_percent": 7.5,
            "minimum_completed_comparisons": 5,
            "minimum_effective_evidence": 3.0,
            "minimum_direction_consistency_percent": 65.0,
            "provisional_minimum_completed_comparisons": 14,
            "provisional_minimum_effective_evidence": 1.5,
            "provisional_minimum_direction_consistency_percent": 55.0,
            "provisional_minimum_learning_confidence_percent": 50.0,
            "provisional_minimum_absolute_bias_percent": 8.0,
            "provisional_gate_status": [],
            "provisional_failed_gates": [],
            "reusable_learning_ready": False,
            "provisional_learning_ready": False,
            "contextual_patterns": {},
            "contextual_learning_ready": False,
            "contextual_guardrail_percent": 12.5,
            "recommendation_only": True,
            "automatic_correction_applied": False,
        }
        core = self.core
        if core is None or not hasattr(core, "planning_engine"):
            return result
        try:
            planning = core.planning_engine.summary() or {}
            learning = planning.get("learning") if isinstance(planning.get("learning"), dict) else {}
        except Exception:  # noqa: BLE001 - forecast must remain available
            return result

        count = int(self._number(learning.get("comparison_count"), 0))
        effective = max(0.0, self._number(learning.get("effective_evidence"), 0.0))
        direction = learning.get("direction_consistency_percent")
        direction_num = self._number(direction, 0.0) if direction is not None else None
        confidence = max(0.0, min(100.0, self._number(learning.get("confidence_percent"), 0.0)))
        reusable = bool(learning.get("reusable_learning_ready"))
        bias_raw = learning.get("average_bias_percent")
        avg_bias = self._number(bias_raw, 0.0) if bias_raw is not None else None
        recommended = max(-15.0, min(15.0, self._number(learning.get("recommended_forecast_correction_percent"), 0.0))) if reusable else 0.0

        # Context-specific forecast calibration.
        # Planning already stores completed pre-day forecast-vs-actual evidence.
        # Forecast now consumes mature Sunny/Cloudy patterns so a system can
        # learn that its installation behaves differently under clear and
        # cloud-dominated conditions instead of using one correction for all days.
        contextual_patterns: dict[str, dict[str, Any]] = {}
        for pattern in list(learning.get("patterns") or []):
            if not isinstance(pattern, dict):
                continue
            label = str(pattern.get("label") or "").strip()
            if label not in {"Sunny", "Cloudy"}:
                continue
            pattern_count = int(self._number(pattern.get("comparison_count"), 0))
            pattern_effective = max(0.0, self._number(pattern.get("effective_evidence"), 0.0))
            bias_raw = pattern.get("average_bias_percent")
            pattern_bias = self._number(bias_raw, 0.0) if bias_raw is not None else None
            qualified_pattern = bool(
                pattern_bias is not None
                and pattern_count >= 5
                and pattern_effective >= 3.0
                and abs(pattern_bias) >= 5.0
            )
            contextual_correction = 0.0
            if qualified_pattern:
                contextual_correction = (-1.0 if pattern_bias > 0 else 1.0) * min(12.5, abs(pattern_bias))
            contextual_patterns[label] = {
                "status": "Ready" if qualified_pattern else "Collecting",
                "comparison_count": pattern_count,
                "effective_evidence": round(pattern_effective, 2),
                "average_accuracy_percent": pattern.get("average_accuracy_percent"),
                "average_bias_percent": round(pattern_bias, 1) if pattern_bias is not None else None,
                "bias_direction": pattern.get("bias_direction"),
                "correction_percent": round(contextual_correction, 1),
                "correction_factor": round(1.0 + contextual_correction / 100.0, 4),
                "qualified": qualified_pattern,
            }

        provisional_gate_status = [
            {
                "id": "completed_comparisons",
                "label": "Completed comparisons",
                "value": count,
                "threshold": 14,
                "unit": "",
                "passed": count >= 14,
            },
            {
                "id": "effective_evidence",
                "label": "Effective weighted evidence",
                "value": round(effective, 2),
                "threshold": 1.5,
                "unit": "",
                "passed": effective >= 1.5,
            },
            {
                "id": "direction_consistency",
                "label": "Direction consistency",
                "value": round(direction_num, 1) if direction_num is not None else None,
                "threshold": 55.0,
                "unit": "%",
                "passed": direction_num is not None and direction_num >= 55.0,
            },
            {
                "id": "learning_confidence",
                "label": "Learning confidence",
                "value": round(confidence, 1),
                "threshold": 50.0,
                "unit": "%",
                "passed": confidence >= 50.0,
            },
            {
                "id": "absolute_bias",
                "label": "Absolute weighted bias",
                "value": round(abs(avg_bias), 1) if avg_bias is not None else None,
                "threshold": 8.0,
                "unit": "%",
                "passed": avg_bias is not None and abs(avg_bias) >= 8.0,
            },
        ]
        failed_gates = [gate["id"] for gate in provisional_gate_status if not gate["passed"]]
        provisional = bool(not reusable and not failed_gates)

        applied = 0.0
        if reusable:
            applied = recommended
        elif provisional and avg_bias is not None:
            # Use only one quarter of the observed historical bias and cap the
            # provisional effect at +/-7.5%.  This prevents noisy legacy evidence
            # from moving a future forecast aggressively before forward trust matures.
            applied = (-1.0 if avg_bias > 0 else 1.0) * min(7.5, abs(avg_bias) * 0.25)

        result.update({
            "completed_comparisons": count,
            "effective_evidence": round(effective, 2),
            "direction_consistency_percent": round(direction_num, 1) if direction_num is not None else None,
            "learning_confidence_percent": round(confidence, 1),
            "recommended_correction_percent": round(recommended if reusable else applied, 1),
            "bias_direction": str(learning.get("bias_direction") or "Collecting"),
            "average_bias_percent": round(avg_bias, 1) if avg_bias is not None else None,
            "reusable_learning_ready": reusable,
            "provisional_learning_ready": provisional,
            "provisional_gate_status": provisional_gate_status,
            "provisional_failed_gates": failed_gates,
            "contextual_patterns": contextual_patterns,
            "contextual_learning_ready": any(
                bool(item.get("qualified")) for item in contextual_patterns.values()
            ),
        })

        try:
            accuracy = core.prediction_accuracy.summary() or {}
            result["forward_matches"] = int(self._number(accuracy.get("sample_count"), 0))
            raw_trust = accuracy.get("trust_percent")
            trust = self._number(raw_trust, -1.0) if raw_trust is not None else None
            result["forecast_trust_percent"] = round(trust, 1) if trust is not None and trust >= 0 else None
        except Exception:  # noqa: BLE001 - historical learning can stand alone
            pass

        if abs(applied) >= 0.5:
            result["applied"] = True
            result["applied_correction_percent"] = round(applied, 1)
            result["correction_factor"] = round(max(0.5, min(1.5, 1.0 + applied / 100.0)), 4)
            result["automatic_correction_applied"] = True
            if reusable:
                result["status"] = "Qualified correction"
                result["reason"] = (
                    f"Reusable planning evidence applies a bounded {applied:+.1f}% solar correction. "
                    "Smart Control permissions and execution logic are unchanged."
                )
            else:
                result["status"] = "Conservative correction"
                result["reason"] = (
                    f"Substantial historical evidence shows {result['bias_direction'].lower()} with "
                    f"{direction_num:.0f}% direction consistency. Zeus applies only {applied:+.1f}% "
                    "while forward-matched trust is still collecting."
                )
        elif reusable:
            result["status"] = "Qualified · balanced"
            result["reason"] = "Reusable planning evidence is qualified and currently balanced; no correction is needed."
        elif count:
            result["status"] = "Learning"
            failed_labels = [gate["label"] for gate in provisional_gate_status if not gate["passed"]]
            if failed_labels:
                result["reason"] = (
                    "Historical evidence is retained; waiting for: " + ", ".join(failed_labels) + "."
                )
            else:
                result["reason"] = "Historical evidence is retained, but the conservative correction gates are not yet all satisfied."
        return result

    def refresh(self) -> dict[str, Any]:
        snapshots = self.data_lake.data.get("snapshots", [])
        now = dt_util.now()
        forecast_start = dt_util.start_of_local_day(now)
        forecast_start_utc = dt_util.as_utc(forecast_start)
        forecast_end_date = forecast_start.date() + timedelta(days=7)
        buckets: dict[tuple[int, int], dict[str, list[float]]] = {}
        hour_buckets: dict[int, dict[str, list[float]]] = {}
        for snap in snapshots[-30240:]:
            try:
                dt = datetime.fromisoformat(str(snap["timestamp"]).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                dt = dt_util.as_local(dt)
            except (KeyError, TypeError, ValueError):
                continue
            flows = snap.get("flows", {}) or {}
            values = {
                "solar": flows.get("solar_power_w"),
                "house": flows.get("house_power_w"),
                "grid_import": flows.get("grid_import_power_w"),
                "grid_export": flows.get("grid_export_power_w"),
            }
            for key in ((dt.weekday(), dt.hour), dt.hour):
                target = buckets.setdefault(key, {"solar": [], "house": [], "grid_import": [], "grid_export": []}) if isinstance(key, tuple) else hour_buckets.setdefault(key, {"solar": [], "house": [], "grid_import": [], "grid_export": []})
                for name, value in values.items():
                    if isinstance(value, (int, float)):
                        target[name].append(float(value))

        # v16.0.268: read-only baseline sampling audit. The production
        # snapshot-trimmed baseline above remains entirely unchanged.
        # Per-day hourly means prevent a high-frequency day from dominating.
        solar_by_day_hour = {}
        for snap in snapshots[-30240:]:
            try:
                stamp = datetime.fromisoformat(str(snap["timestamp"]).replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                local_stamp = dt_util.as_local(stamp)
                value = (snap.get("flows") or {}).get("solar_power_w")
                if not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                    continue
                # Only completed historical days: partial current-day readings
                # otherwise bias an equal-day baseline toward morning hours.
                if local_stamp.date() >= now.date():
                    continue
                key = (local_stamp.date(), local_stamp.hour)
                solar_by_day_hour.setdefault(key, []).append((local_stamp, float(value)))
            except (KeyError, TypeError, ValueError, OverflowError):
                continue

        # Equal-day means and a capped, interval-weighted variant are both
        # diagnostics. Never interpolate across long outages or across hours.
        solar_day_means = {}
        solar_day_weighted = {}
        for key, samples in solar_by_day_hour.items():
            samples.sort(key=lambda pair: pair[0])
            solar_day_means[key] = sum(v for _, v in samples) / len(samples)
            weights = []
            for idx, (stamp, value) in enumerate(samples):
                if idx + 1 < len(samples):
                    duration = (samples[idx + 1][0] - stamp).total_seconds()
                else:
                    duration = 60.0
                duration = max(1.0, min(duration, 900.0))
                weights.append((value, duration))
            solar_day_weighted[key] = sum(v * w for v, w in weights) / sum(w for _, w in weights)

        def solar_baseline_audit(target_date, hour):
            weekday = [(day, h) for day, h in solar_day_means
                       if h == hour and day.weekday() == target_date.weekday()]
            all_days = [(day, h) for day, h in solar_day_means if h == hour]
            # A single matching weekday is not representative. Prefer at
            # least three complete matching weekdays, otherwise all days.
            chosen = weekday if len(weekday) >= 3 else all_days
            if not chosen:
                return None
            equal = sum(solar_day_means[k] for k in chosen) / len(chosen)
            weighted = sum(solar_day_weighted[k] for k in chosen) / len(chosen)
            return {"equal_day_w": round(equal, 1),
                    "interval_weighted_w": round(weighted, 1),
                    "historical_days": len(chosen),
                    "snapshots": sum(len(solar_by_day_hour[k]) for k in chosen),
                    "weekday_only": bool(weekday)}

        weather = self.weather.summary() if self.weather else {}
        forecast_rows = weather.get("forecast", []) if isinstance(weather.get("forecast"), list) else []
        forecast_granularity = str(weather.get("forecast_granularity") or "hourly").lower()
        current_factor = self._number(weather.get("solar_factor"), 1.0) or 1.0

        def average(values):
            if not values:
                return None
            ordered = sorted(values)
            trim = max(0, int(len(ordered) * 0.1))
            sample = ordered[trim:len(ordered)-trim] if trim and len(ordered) > trim * 2 else ordered
            return round(sum(sample) / len(sample), 1)

        def weather_for(dt):
            # A timestamp match alone does not prove usable cloud evidence.
            # Exact hourly matching also prevents one provider row from being
            # spread over multiple missing forecast hours.
            target_local = dt_util.as_local(dt)
            target_utc = target_local.astimezone(timezone.utc)
            best = None
            for row in forecast_rows:
                if not isinstance(row, dict):
                    continue
                raw = row.get("datetime") or row.get("time")
                try:
                    candidate = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                except (TypeError, ValueError, OverflowError):
                    continue
                # A naive provider timestamp has no identifiable UTC offset.
                # Treat it as missing evidence rather than silently assuming
                # UTC, especially around the repeated autumn 02:00 hour.
                if candidate.tzinfo is None or candidate.utcoffset() is None:
                    continue
                candidate_local = dt_util.as_local(candidate)

                condition = str(row.get("condition") or "").strip().lower()
                cloud = row.get("cloud_coverage")
                try:
                    cloud_num = float(cloud) if cloud is not None else None
                    if cloud_num is not None and (not math.isfinite(cloud_num) or not 0 <= cloud_num <= 100):
                        cloud_num = None
                except (TypeError, ValueError, OverflowError):
                    cloud_num = None
                # Temperature, precipitation and a timestamp alone do not
                # determine solar attenuation. Unknown conditions are excluded.
                known_conditions = getattr(self.weather, "CONDITION_FACTORS", {}) if self.weather else {}
                has_condition = condition in known_conditions
                if cloud_num is None and not has_condition:
                    continue
                if forecast_granularity == "daily":
                    if candidate_local.date() != target_local.date():
                        continue
                    factor = self.weather.factor_for(condition if has_condition else None, cloud_num) if self.weather else 1.0
                    return factor, condition if has_condition else None, cloud_num, True

                distance = abs((candidate_local.astimezone(timezone.utc) - target_utc).total_seconds())
                if best is None or distance < best[0]:
                    best = (distance, condition if has_condition else None, cloud_num)

            if best and best[0] <= 30 * 60:
                _, condition, cloud = best
                factor = self.weather.factor_for(condition, cloud) if self.weather else 1.0
                return factor, condition, cloud, True

            # No source-supported weather evidence at this hour: Legacy fallback.
            return 1.0, None, None, False

        flow_summary = self.energy_flow.summary() or {}
        live_flows = flow_summary.get("flows", {}) or {}
        soc = live_flows.get("battery_soc_percent")
        if isinstance(soc, dict):
            soc = soc.get("value") if soc.get("value") is not None else soc.get("percent")
        soc = self._number(soc, -1)
        home_settings = self.core.registry.data.get("home_settings", {}) if self.core is not None and getattr(self.core, "registry", None) is not None else {}
        battery_profile = home_settings.get("battery_profile") if isinstance(home_settings.get("battery_profile"), dict) else {}
        battery_capacity_kwh = self._number(battery_profile.get("capacity_kwh") or battery_profile.get("usable_capacity_kwh") or home_settings.get("battery_capacity_kwh"), 10.0)
        battery_capacity_kwh = max(1.0, battery_capacity_kwh)
        reserve_percent = max(0.0, min(90.0, self._number(battery_profile.get("minimum_soc_percent"), 20.0)))
        max_charge_power_w = max(100.0, self._number(battery_profile.get("max_charge_power_w"), 5000.0))
        max_discharge_power_w = max(100.0, self._number(battery_profile.get("max_discharge_power_w"), 5000.0))
        round_trip_efficiency = max(0.5, min(1.0, self._number(battery_profile.get("round_trip_efficiency"), 0.92)))
        charge_efficiency = round_trip_efficiency ** 0.5
        discharge_efficiency = round_trip_efficiency ** 0.5

        adaptive = self._adaptive_solar_correction()
        correction_factor = self._number(adaptive.get("correction_factor"), 1.0) or 1.0
        contextual_patterns = adaptive.get("contextual_patterns") if isinstance(adaptive.get("contextual_patterns"), dict) else {}

        def forecast_weather_group(condition):
            value = str(condition or "").strip().lower()
            if any(token in value for token in ("sun", "clear", "fair")):
                return "Sunny"
            if any(token in value for token in ("cloud", "overcast", "rain", "shower", "storm", "snow", "fog")):
                return "Cloudy"
            return "Other"

        def contextual_factor(condition):
            group = forecast_weather_group(condition)
            pattern = contextual_patterns.get(group) if group in {"Sunny", "Cloudy"} else None
            if isinstance(pattern, dict) and pattern.get("qualified") is True:
                return (
                    self._number(pattern.get("correction_factor"), 1.0) or 1.0,
                    group,
                    self._number(pattern.get("correction_percent"), 0.0),
                    "weather_context",
                )
            return (
                correction_factor,
                group,
                self._number(adaptive.get("applied_correction_percent"), 0.0),
                "global",
            )

        # Forecast fallback must consume the same canonical daily energy table
        # that powers Zeus Statistics. Raw DataLake summaries can pre-date source
        # corrections and otherwise preserve stale/high export values.
        today_date = now.date()
        analytics_summary = {}
        if self.core is not None and hasattr(self.core, "analytics"):
            try:
                analytics_summary = self.core.analytics.summary() or {}
            except Exception:  # noqa: BLE001 - forecast remains available
                analytics_summary = {}
        canonical_rows = list(((analytics_summary.get("chart_history") or {}).get("total") or []))
        measured_days = []
        for row in canonical_rows:
            if not isinstance(row, dict):
                continue
            day_key = row.get("date")
            try:
                day_date = datetime.fromisoformat(str(day_key)).date()
            except (TypeError, ValueError):
                continue
            if day_date >= today_date:
                continue
            measured_days.append((day_date, row))
        measured_days = measured_days[-60:]

        # V2 must not learn its production magnitude from unverified power
        # snapshots. Reconcile complete historical hourly shapes to the same
        # authoritative daily PV totals used by Zeus Statistics.
        canonical_solar_by_day = {
            day: row.get("solar_energy_kwh") for day, row in measured_days
        }
        hourly_solar_by_day = {}
        for (day, hour), power in solar_day_means.items():
            hourly_solar_by_day.setdefault(day, {})[hour] = power

        def v2_reconciled_baseline(target_date, hour):
            return reconciled_hourly_baseline(
                target_date, hour, hourly_solar_by_day, canonical_solar_by_day
            )


        def robust_daily_value(target_date, field):
            weekday_values = []
            fallback_values = []
            for day_date, row in measured_days:
                value = row.get(field)
                if not isinstance(value, (int, float)) or value < 0:
                    continue
                fallback_values.append(float(value))
                if day_date.weekday() == target_date.weekday():
                    weekday_values.append(float(value))
            values = weekday_values[-8:] if len(weekday_values) >= 2 else fallback_values[-21:]
            if not values:
                return None
            values = sorted(values)
            # Median is deliberately used for forecast fallback. It is resistant
            # to a few unusually sunny/export-heavy historical days and does not
            # claim weather knowledge that Zeus does not have.
            middle = len(values) // 2
            median = values[middle] if len(values) % 2 else (values[middle - 1] + values[middle]) / 2
            return round(median, 3)

        canonical_today = dict(((analytics_summary.get("periods") or {}).get("today") or {}))

        # Experimental installations default to V2. Retain a deliberate
        # legacy selection for existing installations and manual rollback.
        forecast_mode = "legacy" if home_settings.get("solar_forecast_engine_mode") == "legacy" else "v2"
        pv_capacity_kwp = self._number(home_settings.get("pv_capacity_kwp") or home_settings.get("pv_capacity"), 0.0)
        pv_capacity_w = pv_capacity_kwp * 1000.0 if pv_capacity_kwp > 0 else None

        # Detect persistent overcast from timestamped hourly forecast evidence.
        # Do not infer a whole-day condition from one fog/rain icon, and do not
        # apply this guard to days without enough weather coverage.
        persistent_overcast_days = set()
        for day_offset in range(8):
            day = forecast_start.date() + timedelta(days=day_offset)
            observed = []
            for hour in range(8, 18):
                # Daytime cloud guard is evaluated on local calendar dates.
                # Construct each day's wall time directly rather than shifting
                # an aware datetime across a DST boundary.
                sample = dt_util.as_local(
                    dt_util.start_of_local_day(day) + timedelta(hours=hour)
                )
                _, sample_condition, sample_cloud, matched = weather_for(sample)
                if not matched:
                    continue
                try:
                    cloud_pct = float(sample_cloud)
                except (TypeError, ValueError):
                    continue
                if math.isfinite(cloud_pct):
                    observed.append((cloud_pct, str(sample_condition or '').lower()))
            if len(observed) >= 8 and sum(cloud >= 80 for cloud, _ in observed) >= 8:
                persistent_overcast_days.add(day)

        # Shadow-only independent radiation: astronomical daylight boundaries
        # are cached by local target date. Never infer daylight from a nonzero
        # historical baseline, which can contain overnight measurement noise.
        independent_daylight_cache = {}
        def independent_daylight_fraction(local_hour):
            day = local_hour.date()
            if day not in independent_daylight_cache:
                try:
                    from astral import Observer
                    from astral.sun import sun as astral_sun
                    hass = self.core.hass if self.core is not None else None
                    if hass is None:
                        raise ValueError("forecast_core_unavailable")
                    observer = Observer(latitude=float(hass.config.latitude),
                                        longitude=float(hass.config.longitude),
                                        elevation=float(hass.config.elevation or 0))
                    events = astral_sun(observer, date=day, tzinfo=timezone.utc)
                    independent_daylight_cache[day] = (events["sunrise"], events["sunset"])
                except (ValueError, TypeError, KeyError, OverflowError, ImportError):
                    independent_daylight_cache[day] = None
            bounds = independent_daylight_cache[day]
            if bounds is None:
                return None
            start = dt_util.as_utc(local_hour)
            end = start + timedelta(hours=1)
            sunrise, sunset = bounds
            overlap = max(0.0, (min(end, sunset) - max(start, sunrise)).total_seconds())
            return min(1.0, overlap / 3600.0)

        hourly = []
        projected_soc = soc if 0 <= soc <= 100 else None
        for offset in range(170):
            dt = dt_util.as_local(forecast_start_utc + timedelta(hours=offset))
            if dt.date() >= forecast_end_date:
                break
            weekday_sample = buckets.get((dt.weekday(), dt.hour), {})
            fallback = hour_buckets.get(dt.hour, {})
            solar_values = weekday_sample.get("solar") or fallback.get("solar", [])
            house_values = weekday_sample.get("house") or fallback.get("house", [])
            grid_import_values = weekday_sample.get("grid_import") or fallback.get("grid_import", [])
            grid_export_values = weekday_sample.get("grid_export") or fallback.get("grid_export", [])
            baseline_solar = average(solar_values)
            house = average(house_values)
            baseline_grid_import = average(grid_import_values)
            baseline_grid_export = average(grid_export_values)
            factor, condition, cloud, weather_forecast_applied = weather_for(dt)
            if weather_forecast_applied and forecast_granularity == "hourly" and condition == "clear-night":
                normalized = daylight_condition(condition, independent_daylight_fraction(dt))
                if normalized != condition:
                    condition = normalized
                    factor = self.weather.factor_for(condition, cloud)
            raw_solar = round(max((baseline_solar or 0) * factor, 0), 1) if baseline_solar is not None else None
            learned_factor, calibration_context, contextual_correction_percent, calibration_source = contextual_factor(condition)
            if forecast_mode == "v2":
                # V2 outcomes are not yet consistently tied to authoritative
                # measured PV energy. Planning's Legacy-trained correction must
                # not calibrate V2 until chronological forward trust is proven.
                learned_factor = 1.0
                contextual_correction_percent = 0.0
                calibration_source = "v2_unverified_calibration_disabled"
            adjusted_solar = round(max((raw_solar or 0) * learned_factor, 0), 1) if raw_solar is not None else None
            legacy_solar = adjusted_solar
            v2_solar = None
            v2_guard_reasons = []
            v2_baseline_days = None
            v2_cloud_factor = None
            v2_baseline_power_w = None
            v2_pre_guard_power_w = None
            v2_after_cloud_before_condition_w = None
            v2_after_condition_before_caps_w = None
            v2_after_legacy_caps_w = None
            v2_legacy_ceiling_counterfactual_w = None
            v2_legacy_ceiling_counterfactual_guards = []
            v2_fallback_reason = None
            v21_without_persistent_w = None
            v21_without_legacy_w = None
            v230_reduced_cloud_w = None
            v21_diffuse_candidate_w = None
            v21_independent_radiation_w = None
            if forecast_mode == "v2":
                alternative = v2_reconciled_baseline(dt.date(), dt.hour)
                if alternative is not None and alternative["historical_days"] >= 2:
                    v2_baseline_days = alternative["historical_days"]
                    v2_baseline_power_w = alternative["equal_day_w"]
                    cloud_num = None
                    try:
                        cloud_num = float(cloud) if cloud is not None else None
                        # A cloud percentage outside 0..100 is invalid
                        # evidence, not an instruction to assume clear or
                        # fully overcast sky. Use the Legacy fallback.
                        if cloud_num is not None and (
                            not math.isfinite(cloud_num) or
                            cloud_num < 0.0 or cloud_num > 100.0
                        ):
                            cloud_num = None
                    except (ValueError, TypeError):
                        cloud_num = None
                    if weather_forecast_applied and cloud_num is not None:
                        v2_factor = max(0.08, 1.0 - max(0.0, min(100.0, cloud_num)) / 150.0)
                    else:
                        # Preserve the reconciled baseline when a known condition
                        # is available. This is not a synthetic cloud percentage.
                        v2_factor = condition_fallback(factor, weather_forecast_applied, condition)
                        v2_guard_reasons.append(
                            "condition_only_reconciled_baseline" if v2_factor is not None else
                            "weather_unavailable_legacy_fallback"
                        )
                    v2_cloud_factor = round(v2_factor, 4) if v2_factor is not None and cloud_num is not None else None
                    if v2_factor is not None and cloud_num is not None:
                        v2_after_cloud_before_condition_w = round(max(0.0, alternative["equal_day_w"] * v2_factor), 1)
                    # Explicit fog/precipitation conditions provide information
                    # about opacity beyond cloud percentage. Reuse existing
                    # WeatherEngine condition factors as a ceiling for V2;
                    # ordinary "cloudy" hours retain the numeric cloud model.
                    condition_key = str(condition or "").strip().lower()
                    adverse_condition_factors = {
                        "fog": 0.28, "rainy": 0.22, "pouring": 0.12,
                        "lightning-rainy": 0.10, "snowy": 0.18,
                        "snowy-rainy": 0.12,
                    }
                    if v2_factor is not None and weather_forecast_applied and condition_key in adverse_condition_factors:
                        if v2_factor > adverse_condition_factors[condition_key]:
                            v2_guard_reasons.append("adverse_weather")
                        v2_factor = min(v2_factor, adverse_condition_factors[condition_key])
                    v2_solar = (max(0.0, alternative["equal_day_w"] * v2_factor * learned_factor)
                                if v2_factor is not None else legacy_solar)
                    v2_pre_guard_power_w = round(v2_solar, 1) if v2_solar is not None else None
                    v2_after_condition_before_caps_w = v2_pre_guard_power_w
                    # Shadow-only counterfactual: keep the adverse-weather factor,
                    # but remove BOTH Legacy-relative ceilings.
                    v21_without_legacy_w = max(0.0, v2_solar)
                    # V2.1 shadow-only diffuse-light candidate: use the same
                    # reconciled historical p80 baseline and frozen weather,
                    # but avoid compounding Legacy ceilings. Cloud opacity is
                    # not zero irradiance: test a modest diffuse transmission
                    # floor under fog/clouds, lower under precipitation.
                    # This is an empirical hypothesis, NOT calibrated irradiance.
                    if v2_factor is not None and weather_forecast_applied and cloud_num is not None:
                        diffuse_floor = (0.42 if condition_key in ("fog", "cloudy", "partlycloudy")
                                         else 0.26 if condition_key in adverse_condition_factors
                                         else 0.38)
                        transmission = max(v2_factor, diffuse_floor * (cloud_num / 100.0))
                        v21_diffuse_candidate_w = max(0.0, alternative["equal_day_w"] * transmission)
                    else:
                        # Missing numeric weather evidence: no invented diffuse correction.
                        v21_diffuse_candidate_w = legacy_solar
                    # V2.1 independent direct + diffuse radiation hypothesis.
                    # Shadow only: no Legacy ceiling, no learned V2 multiplier,
                    # and no effect on adjusted_solar, battery, grid or control.
                    # The historical p80 shape is NOT clear-sky normalized;
                    # accordingly this is an uncalibrated diagnostic, not a
                    # deployable or validated irradiance forecast.
                    if v2_factor is not None and weather_forecast_applied and cloud_num is not None:
                        cloud_fraction = cloud_num / 100.0
                        # Direct beam declines quickly under cloud, while a
                        # nonzero diffuse component remains. These coefficients
                        # are explicit hypotheses, not learned site parameters.
                        direct_share = 0.70
                        diffuse_share = 0.30
                        direct_transmission = max(0.02, (1.0 - cloud_fraction) ** 1.6)
                        diffuse_transmission = max(0.12, 1.0 - 0.70 * cloud_fraction)
                        if condition_key in ("rainy", "pouring", "lightning-rainy", "snowy", "snowy-rainy"):
                            direct_transmission *= 0.50
                            diffuse_transmission *= 0.65
                        elif condition_key == "fog":
                            direct_transmission *= 0.35
                            diffuse_transmission *= 0.85
                        radiation_factor = direct_share * direct_transmission + diffuse_share * diffuse_transmission
                        # A full-night hour must be exactly zero. Partial
                        # sunrise/sunset buckets contribute only daylight share.
                        # If astronomy is unavailable, leave this shadow value
                        # missing rather than inventing nighttime production.
                        daylight_share = independent_daylight_fraction(dt)
                        v21_independent_radiation_w = (max(0.0, alternative["equal_day_w"] * radiation_factor) * daylight_share
                                                      if daylight_share is not None else None)
                    # Read-only reconstruction of v16.0.565 Legacy-relative
                    # ceilings, using the SAME baseline and weather inputs as
                    # the active v16.0.566 calculation. Never feed this value
                    # into planning, frozen forecasts or controls.
                    old_ceiling_w = max(0.0, v2_solar)
                    if weather_forecast_applied and cloud_num is not None and legacy_solar is not None:
                        if cloud_num >= 80.0:
                            limit = max(0.0, legacy_solar) * 1.25
                            if old_ceiling_w > limit:
                                v2_legacy_ceiling_counterfactual_guards.append("heavy_cloud_legacy_ceiling")
                            old_ceiling_w = min(old_ceiling_w, limit)
                        elif cloud_num >= 60.0:
                            limit = max(0.0, legacy_solar) * 1.50
                            if old_ceiling_w > limit:
                                v2_legacy_ceiling_counterfactual_guards.append("cloud_legacy_ceiling")
                            old_ceiling_w = min(old_ceiling_w, limit)
                    if v2_factor is not None and dt.date() in persistent_overcast_days and legacy_solar is not None:
                        limit = max(0.0, legacy_solar)
                        if old_ceiling_w > limit:
                            v2_legacy_ceiling_counterfactual_guards.append("persistent_overcast_ceiling")
                        old_ceiling_w = min(old_ceiling_w, limit)
                    if pv_capacity_w is not None:
                        old_ceiling_w = min(old_ceiling_w, pv_capacity_w)
                    if independent_daylight_fraction(dt) == 0.0:
                        old_ceiling_w = 0.0
                    v2_legacy_ceiling_counterfactual_w = round(old_ceiling_w, 1)
                    # v16.0.566 LOCAL: do not cap the reconciled V2 baseline
                    # against Legacy's independently weather-attenuated value.
                    # That cross-model ceiling double-constrains V2, and can
                    # systematically suppress output when historical baselines
                    # differ. The numeric cloud and adverse-condition guards
                    # above remain in force. This is a LOCAL evaluation change.
                    # Shadow-only B: weaker cloud attenuation, with all downstream
                    # condition, Legacy and capacity guards recomputed independently.
                    if v2_factor is not None and cloud_num is not None and weather_forecast_applied:
                        shadow_factor = max(0.08, 1.0 - cloud_num / 300.0)
                        if condition_key in adverse_condition_factors:
                            shadow_factor = min(shadow_factor, adverse_condition_factors[condition_key])
                        shadow_w = max(0.0, alternative["equal_day_w"] * shadow_factor * learned_factor)
                        if legacy_solar is not None:
                            if cloud_num >= 80.0:
                                shadow_w = min(shadow_w, max(0.0, legacy_solar) * 1.25)
                            elif cloud_num >= 60.0:
                                shadow_w = min(shadow_w, max(0.0, legacy_solar) * 1.50)
                            if dt.date() in persistent_overcast_days:
                                shadow_w = min(shadow_w, max(0.0, legacy_solar))
                        if pv_capacity_w is not None:
                            shadow_w = min(shadow_w, pv_capacity_w)
                        v230_reduced_cloud_w = round(shadow_w, 1)
                    v2_after_legacy_caps_w = round(v2_solar, 1) if v2_solar is not None else None
                    # Shadow-only: retain heavy-cloud ceiling, omit only
                    # persistent-overcast ceiling. No production impact.
                    v21_without_persistent_w = max(0.0, v2_solar)
                    # v16.0.566 LOCAL: persistent-overcast Legacy-relative
                    # ceiling removed from V2. Weather opacity and adverse
                    # conditions remain applied before this point.
                    if pv_capacity_w is not None:
                        v2_solar = min(v2_solar, pv_capacity_w)
                    # A physically dark hour cannot generate PV. The
                    # reconciled baseline may retain recorder noise outside
                    # astronomical daylight; never pass that noise to energy
                    # planning. Preserve unknown astronomy as unknown rather
                    # than guessing a sunrise/sunset time.
                    daylight_fraction = independent_daylight_fraction(dt)
                    if daylight_fraction == 0.0 and v2_solar > 0:
                        v2_guard_reasons.append("astronomical_night_zero")
                        v2_solar = 0.0
                    v2_solar = round(v2_solar, 1)
                    v21_without_persistent_w = round(min(v21_without_persistent_w, pv_capacity_w) if pv_capacity_w is not None else v21_without_persistent_w, 1)
                    v21_without_legacy_w = round(min(v21_without_legacy_w, pv_capacity_w) if pv_capacity_w is not None else v21_without_legacy_w, 1)
                    if v21_diffuse_candidate_w is not None:
                        v21_diffuse_candidate_w = round(min(v21_diffuse_candidate_w, pv_capacity_w)
                            if pv_capacity_w is not None else v21_diffuse_candidate_w, 1)
                    if v21_independent_radiation_w is not None:
                        v21_independent_radiation_w = round(min(v21_independent_radiation_w, pv_capacity_w)
                            if pv_capacity_w is not None else v21_independent_radiation_w, 1)
                    adjusted_solar = v2_solar
                else:
                    # A missing canonical hourly baseline is not zero PV.
                    # Preserve the exact Legacy planning value and mark the
                    # fallback explicitly in the same-hour V2 evidence.
                    v2_guard_reasons.append("historical_baseline_missing_legacy_fallback")
                    v2_fallback_reason = "historical_baseline_missing"
                    v2_solar = legacy_solar
                    v2_legacy_ceiling_counterfactual_w = legacy_solar
                    v2_pre_guard_power_w = legacy_solar
                    adjusted_solar = legacy_solar
                    # Baseline fallback is not evidence for ceiling removal.
                    # Preserve the identical fallback in both shadows.
                    v21_without_persistent_w = legacy_solar
                    v21_without_legacy_w = legacy_solar
                    v21_diffuse_candidate_w = legacy_solar
            net_w = (adjusted_solar or 0) - (house or 0)
            hour_start = dt_util.as_utc(dt)
            duration = max(0.0, min(1.0, (hour_start + timedelta(hours=1) - dt_util.as_utc(now)).total_seconds() / 3600.0))
            start_soc = projected_soc
            projected_soc, expected_battery_charge_w, battery_available_w = battery_projection_step(
                projected_soc, net_w, duration, battery_capacity_kwh, reserve_percent,
                max_charge_power_w, max_discharge_power_w, charge_efficiency, discharge_efficiency)
            flexible_surplus_w = max(net_w - expected_battery_charge_w, 0.0) if duration else 0.0
            grid_import = max(-net_w - battery_available_w, 0.0) if duration else 0.0
            grid_export = flexible_surplus_w
            hourly.append({
                "time": dt.replace(minute=0, second=0, microsecond=0).isoformat(),
                "hour": dt.hour,
                "baseline_solar_power_w": baseline_solar,
                "raw_solar_power_w": raw_solar,
                "solar_power_w": adjusted_solar,
                "legacy_solar_power_w": legacy_solar,
                "v2_solar_power_w": v2_solar,
                "v2_legacy_ceiling_counterfactual_w": v2_legacy_ceiling_counterfactual_w,
                "v2_legacy_ceiling_counterfactual_guards": v2_legacy_ceiling_counterfactual_guards,
                "forecast_engine_mode": forecast_mode,
                "v2_guard_reasons": v2_guard_reasons,
                "v2_baseline_days": v2_baseline_days,
                "v2_cloud_factor": v2_cloud_factor,
                "v2_baseline_power_w": v2_baseline_power_w,
                "v2_pre_guard_power_w": v2_pre_guard_power_w,
                "v2_after_cloud_before_condition_w": v2_after_cloud_before_condition_w,
                "v2_after_condition_before_caps_w": v2_after_condition_before_caps_w,
                "v2_after_legacy_caps_w": v2_after_legacy_caps_w,
                "v2_fallback_reason": v2_fallback_reason,
                "v21_without_persistent_w": v21_without_persistent_w,
                "v21_without_legacy_w": v21_without_legacy_w,
                "v230_reduced_cloud_w": v230_reduced_cloud_w,
                "v21_diffuse_candidate_w": v21_diffuse_candidate_w,
                "v21_independent_radiation_w": v21_independent_radiation_w,
                "adaptive_correction_percent": round(contextual_correction_percent, 1),
                "calibration_context": calibration_context,
                "calibration_source": calibration_source,
                "shadow_calibration_multiplier": learned_factor,
                "global_adaptive_correction_percent": 0.0 if forecast_mode == "v2" else adaptive.get("applied_correction_percent", 0.0),
                "house_power_w": house,
                "surplus_power_w": round(max(net_w, 0), 1) if adjusted_solar is not None and house is not None else None,
                "expected_battery_charge_power_w": round(expected_battery_charge_w, 1),
                "flexible_surplus_power_w": round(flexible_surplus_w, 1) if adjusted_solar is not None and house is not None else None,
                "grid_import_power_w": round(grid_import, 1),
                "grid_export_power_w": round(grid_export, 1),
                "historical_grid_import_power_w": baseline_grid_import,
                "historical_grid_export_power_w": baseline_grid_export,
                "projected_battery_soc_percent": round(projected_soc, 1) if projected_soc is not None and duration else None,
                "projection_start_soc_percent": start_soc if duration else None,
                "projection_duration_hours": duration,
                "weather_factor": round(factor, 3),
                "condition": condition,
                "cloud_coverage": cloud,
                "weather_forecast_applied": weather_forecast_applied,
                "sample_count": max(len(solar_values), len(house_values)),
            })

        production_history_ready = any(h["sample_count"] > 0 for h in hourly)

        def energy(rows, key):
            return round(sum((h.get(key) or 0) for h in rows) / 1000, 2)

        def row_local_time(row):
            try:
                value = datetime.fromisoformat(str(row.get("time") or ""))
                if value.tzinfo is None:
                    value = value.replace(tzinfo=timezone.utc)
                return dt_util.as_local(value)
            except (TypeError, ValueError):
                return None

        def rows_overlapping(start, end):
            selected = []
            for row in hourly:
                row_start = row_local_time(row)
                if row_start is None:
                    continue
                row_end = dt_util.as_local(dt_util.as_utc(row_start) + timedelta(hours=1))
                if dt_util.as_utc(row_end) > dt_util.as_utc(start) and dt_util.as_utc(row_start) < dt_util.as_utc(end):
                    selected.append(row)
            return selected

        def energy_between(start, end, key):
            # Hourly forecast rows represent average power across their local
            # one-hour interval. Weight the first/last partial hour so the public
            # "next 24h" contract is genuinely rolling from the refresh time,
            # rather than silently meaning Today/Tomorrow calendar totals.
            total_wh = 0.0
            for row in rows_overlapping(start, end):
                row_start = row_local_time(row)
                if row_start is None:
                    continue
                row_end = dt_util.as_local(dt_util.as_utc(row_start) + timedelta(hours=1))
                overlap_start = max((start, row_start), key=dt_util.as_utc)
                overlap_end = min((end, row_end), key=dt_util.as_utc)
                overlap_hours = max(0.0, (dt_util.as_utc(overlap_end) - dt_util.as_utc(overlap_start)).total_seconds() / 3600.0)
                total_wh += (row.get(key) or 0) * overlap_hours
            return round(total_wh / 1000.0, 2)

        rolling_24_end = dt_util.as_local(dt_util.as_utc(now) + timedelta(hours=24))
        rolling_48_end = dt_util.as_local(dt_util.as_utc(now) + timedelta(hours=48))
        def soc_at(end):
            rows = rows_overlapping(now, end)
            if not rows:
                return None
            row = rows[-1]
            start = row.get("projection_start_soc_percent")
            finish = row.get("projected_battery_soc_percent")
            if start is None or finish is None:
                return None
            interval_start = max(dt_util.as_utc(now), dt_util.as_utc(row_local_time(row)))
            fraction = min(1.0, max(0.0, (dt_util.as_utc(end) - interval_start).total_seconds() / 3600 / row["projection_duration_hours"]))
            return round(start + (finish - start) * fraction, 1)

        today_rows = rows_overlapping(now, rolling_24_end)
        tomorrow_rows = rows_overlapping(rolling_24_end, rolling_48_end)
        raw_today_solar = energy_between(now, rolling_24_end, "raw_solar_power_w")
        raw_tomorrow_solar = energy_between(rolling_24_end, rolling_48_end, "raw_solar_power_w")
        today_solar = energy_between(now, rolling_24_end, "solar_power_w")
        tomorrow_solar = energy_between(rolling_24_end, rolling_48_end, "solar_power_w")
        today_load = energy_between(now, rolling_24_end, "house_power_w")
        tomorrow_load = energy_between(rolling_24_end, rolling_48_end, "house_power_w")
        today_import = energy_between(now, rolling_24_end, "grid_import_power_w")
        tomorrow_import = energy_between(rolling_24_end, rolling_48_end, "grid_import_power_w")
        today_export = energy_between(now, rolling_24_end, "grid_export_power_w")
        tomorrow_export = energy_between(rolling_24_end, rolling_48_end, "grid_export_power_w")

        rolling_valid = [h for h in rows_overlapping(now, rolling_24_end) if h.get("sample_count", 0) > 0]
        # Compare absolute instants, not local wall times: at DST fall-back,
        # the second 02:00 is later than the first even though both display 02:00.
        future_window_rows = [
            h for h in rolling_valid
            if row_local_time(h) is not None
            and dt_util.as_utc(row_local_time(h)) >= dt_util.as_utc(now)
        ]
        best = max(future_window_rows, key=lambda h: h.get("surplus_power_w") or 0, default=None)

        daily_forecast = []
        for day_offset in range(7):
            target_date = forecast_start.date() + timedelta(days=day_offset)
            rows = [h for h in hourly if row_local_time(h) is not None
                    and row_local_time(h).date() == target_date]
            peak = max(rows, key=lambda h: h.get("solar_power_w") or 0, default=None)
            conditions = [str(h.get("condition")) for h in rows if h.get("condition") and h.get("weather_forecast_applied")]
            weather_applied = any(bool(r.get("weather_forecast_applied")) for r in rows)
            # Some HA hourly weather providers expose cloud/precipitation for each
            # hour but omit a textual condition. The weather factor has still been
            # applied to every matched hourly solar value. Never relabel such a
            # weather-adjusted day as historical-only merely because condition text
            # is absent.
            condition = (
                max(set(conditions), key=conditions.count)
                if conditions
                else "hourly-weather-forecast" if weather_applied
                else "historical-baseline"
            )
            end_soc = next((r.get("projected_battery_soc_percent") for r in reversed(rows) if r.get("projected_battery_soc_percent") is not None), None)

            model_solar = energy(rows, "solar_power_w")
            model_load = energy(rows, "house_power_w")
            model_import = energy(rows, "grid_import_power_w")
            model_export = energy(rows, "grid_export_power_w")

            measured_solar_baseline = robust_daily_value(target_date, "solar_energy_kwh")
            measured_load_baseline = robust_daily_value(target_date, "house_energy_kwh")
            measured_import_baseline = robust_daily_value(target_date, "grid_import_energy_kwh")
            measured_export_baseline = robust_daily_value(target_date, "grid_export_energy_kwh")

            # Today is always hybrid evidence: canonical measured energy for the
            # elapsed part of the local day plus only the modelled remainder. This
            # prevents a weather-enabled forecast from re-predicting hours that
            # Home Assistant has already measured. Future calendar days retain the
            # existing weather-first / robust canonical-history fallback contract.
            if day_offset == 0 and canonical_today:
                day_end = dt_util.start_of_local_day(forecast_start.date() + timedelta(days=1))
                future_rows = rows_overlapping(now, day_end)
                future_weather_applied = any(bool(r.get("weather_forecast_applied")) for r in future_rows)

                actual_solar = max(0.0, self._number(canonical_today.get("solar_energy_kwh"), 0.0))
                actual_load = max(0.0, self._number(canonical_today.get("house_energy_kwh"), 0.0))
                actual_import = max(0.0, self._number(canonical_today.get("grid_import_energy_kwh"), 0.0))
                actual_export = max(0.0, self._number(canonical_today.get("grid_export_energy_kwh"), 0.0))

                expected_solar = actual_solar + energy_between(now, day_end, "solar_power_w")
                expected_load = actual_load + energy_between(now, day_end, "house_power_w")
                if future_weather_applied:
                    expected_import = actual_import + energy_between(now, day_end, "grid_import_power_w")
                    expected_export = actual_export + energy_between(now, day_end, "grid_export_power_w")
                    evidence_method = "measured_today_plus_remaining_weather_hourly_model"
                else:
                    # Preserve the proven canonical grid fallback when weather
                    # evidence is absent; do not invent battery/grid routing.
                    expected_import = actual_import + energy_between(now, day_end, "historical_grid_import_power_w")
                    expected_export = actual_export + energy_between(now, day_end, "historical_grid_export_power_w")
                    evidence_method = "measured_today_plus_remaining_historical_profile"
            elif not weather_applied:
                expected_solar = measured_solar_baseline if measured_solar_baseline is not None else model_solar
                expected_load = measured_load_baseline if measured_load_baseline is not None else model_load
                expected_import = measured_import_baseline if measured_import_baseline is not None else model_import
                expected_export = measured_export_baseline if measured_export_baseline is not None else model_export
                evidence_method = "canonical_completed_day_weekday_median"
            else:
                expected_solar = model_solar
                expected_load = model_load
                expected_import = model_import
                expected_export = model_export
                evidence_method = "weather_adjusted_hourly_model"

            matched_weather_rows = [
                {
                    "time": r.get("time"),
                    "condition": r.get("condition"),
                    "weather_forecast_applied": bool(r.get("weather_forecast_applied")),
                    "weather_factor": r.get("weather_factor"),
                    "cloud_coverage": r.get("cloud_coverage"),
                }
                for r in rows if r.get("weather_forecast_applied")
            ][:6]
            # Read-only astronomical daylight evidence. Use Home Assistant's
            # configured installation location and the target calendar date.
            # The actual forecast pipeline and its hourly baselines are unchanged.
            sunrise_utc = sunset_utc = None
            daylight_failure = None
            daylight_parsed_hours = 0
            try:
                # Compute from the configured installation coordinates directly.
                # Some installations do not provide sunrise/sunset via the
                # optional Home Assistant sun helper. Astral is an HA dependency.
                from astral import Observer
                from astral.sun import sun as astral_sun
                # ForecastEngine does not own `hass`; its attached AionCore
                # provides the canonical Home Assistant instance.
                hass = self.core.hass if self.core is not None else None
                if hass is None:
                    raise ValueError("forecast_core_unavailable")
                observer = Observer(
                    latitude=float(hass.config.latitude),
                    longitude=float(hass.config.longitude),
                    elevation=float(hass.config.elevation or 0),
                )
                events = astral_sun(observer, date=target_date, tzinfo=timezone.utc)
                sunrise_utc = events.get("sunrise")
                sunset_utc = events.get("sunset")
            except Exception as err:
                # Never disclose location coordinates or exception arguments.
                daylight_failure = "astronomy:" + type(err).__name__
                sunrise_utc = sunset_utc = None
            daylight_rows = []
            if sunrise_utc is not None and sunset_utc is not None and sunset_utc > sunrise_utc:
                for r in rows:
                    try:
                        at = dt_util.parse_datetime(str(r.get("time") or ""))
                        if at is None:
                            continue
                        at = dt_util.as_utc(at)
                        daylight_parsed_hours += 1
                    except (TypeError, ValueError, OverflowError):
                        continue
                    # Include hourly buckets intersecting daylight. A boundary
                    # bucket counts as one hour of weather coverage, not as one
                    # full astronomical daylight hour.
                    if at < sunset_utc and at + timedelta(hours=1) > sunrise_utc:
                        daylight_rows.append(r)
            matched_daylight = [r for r in daylight_rows if r.get("weather_forecast_applied")]
            baseline_daylight_wh = sum(max(0.0, float(r.get("baseline_solar_power_w") or 0)) for r in daylight_rows)
            matched_baseline_wh = sum(max(0.0, float(r.get("baseline_solar_power_w") or 0)) for r in matched_daylight)
            daylight_available = sunrise_utc is not None and sunset_utc is not None and sunset_utc > sunrise_utc and daylight_parsed_hours > 0
            if daylight_failure is None and not daylight_available:
                daylight_failure = "invalid_sun_boundaries" if sunrise_utc is None or sunset_utc is None or sunset_utc <= sunrise_utc else "no_parseable_hourly_timestamps"
            baseline_trace = energy(rows, "baseline_solar_power_w")
            raw_trace = energy(rows, "raw_solar_power_w")
            calibrated_trace = energy(rows, "solar_power_w")
            # v16.0.243: diagnostic-only counterfactual cloud models.
            # Preserve the production weather and calibration pipeline unchanged.
            # Candidate outputs are not used for planning, control or sensor states.
            # Read-only counterfactuals use exactly the weather factor that the
            # production hourly forecast consumed. This is critical for weather
            # providers that expose condition factors but no cloud percentage.
            shadow_totals = {"moderate": 0.0, "lighter": 0.0}
            shadow_numeric = shadow_condition = shadow_factor = 0
            shadow_unmatched = shadow_invalid = 0
            shadow_weather_hours = 0
            for shadow_row in rows:
                try:
                    baseline = shadow_row.get("baseline_solar_power_w")
                    if baseline is None:
                        continue
                    baseline = max(0.0, float(baseline))
                    multiplier = float(shadow_row.get("shadow_calibration_multiplier") or 1.0)
                    original_factor = float(shadow_row.get("weather_factor"))
                    if not all(math.isfinite(x) for x in (baseline, multiplier, original_factor)):
                        shadow_invalid += 1
                        continue
                    original_factor = max(0.0, min(1.0, original_factor))
                except (ValueError, TypeError, OverflowError):
                    shadow_invalid += 1
                    continue
                if shadow_row.get("weather_forecast_applied"):
                    shadow_weather_hours += 1
                    raw_cloud = shadow_row.get("cloud_coverage")
                    try:
                        cloud = float(raw_cloud) if raw_cloud is not None else None
                        if cloud is not None and not math.isfinite(cloud):
                            cloud = None
                    except (ValueError, TypeError, OverflowError):
                        cloud = None
                    if cloud is not None:
                        cloud = max(0.0, min(100.0, cloud))
                        shadow_numeric += 1
                        factors = (max(0.08, 1.0 - cloud / 150.0),
                                   max(0.08, 1.0 - cloud / 200.0))
                    else:
                        # Re-scale the *actual applied attenuation*, not an
                        # invented cloud-cover percentage. This also supports
                        # HA providers that only expose weather conditions.
                        if shadow_row.get("condition"):
                            shadow_condition += 1
                        else:
                            shadow_factor += 1
                        loss = max(0.0, 1.0 - original_factor)
                        factors = (max(0.08, 1.0 - loss * 115.0 / 150.0),
                                   max(0.08, 1.0 - loss * 115.0 / 200.0))
                else:
                    shadow_unmatched += 1
                    factors = (1.0, 1.0)
                shadow_totals["moderate"] += baseline * factors[0] * multiplier / 1000.0
                shadow_totals["lighter"] += baseline * factors[1] * multiplier / 1000.0
            shadow_ready = bool(shadow_weather_hours) and shadow_invalid == 0
            shadow_diagnostics = {
                "target_date": target_date.isoformat(),
                "current_production_forecast_kwh": round(max(expected_solar, 0.0), 2),
                "moderate_cloud_kwh": round(shadow_totals["moderate"], 2) if shadow_ready else None,
                "lighter_cloud_kwh": round(shadow_totals["lighter"], 2) if shadow_ready else None,
                "cloud_matched_sample_hours": shadow_numeric,
                "cloud_estimated_sample_hours": shadow_condition,
                "cloud_factor_derived_hours": shadow_factor,
                "cloud_unknown_sample_hours": shadow_unmatched,
                "cloud_invalid_sample_hours": shadow_invalid,
                "cloud_comparison_status": "Available · factor-derived where needed" if shadow_ready else "Unavailable · no valid weather evidence",
                "method": "read_only_counterfactual_from_applied_weather_factor",
                "note": "Non-numeric weather uses applied production weather factor, not estimated cloud percentage. No production/control changes.",
            }
            # v16.0.267: read-only attenuation sensitivity test. These are
            # counterfactuals, not new production forecasts. Reuse the exact
            # existing hourly baselines and calibration multipliers. Historical
            # solar samples already contain weather variability, so compare
            # attenuation strengths without claiming a physical irradiance model.
            sensitivity = {"production_factor": 0.0, "moderate_factor": 0.0,
                           "lighter_factor": 0.0, "very_light_factor": 0.0,
                           "unattenuated_baseline": 0.0}
            sensitivity_hours = {"numeric_cloud": 0, "condition_only": 0,
                                 "missing_weather": 0, "invalid_rows": 0}
            sensitivity_daylight = []
            for sr in rows:
                try:
                    base = float(sr.get("baseline_solar_power_w"))
                    cal = float(sr.get("shadow_calibration_multiplier") or 1.0)
                    original = float(sr.get("weather_factor"))
                    if not all(math.isfinite(v) for v in (base, cal, original)):
                        raise ValueError("nonfinite")
                    base = max(0.0, base)
                    original = max(0.0, min(1.0, original))
                except (TypeError, ValueError, OverflowError):
                    sensitivity_hours["invalid_rows"] += 1
                    continue
                cloud = None
                if sr.get("weather_forecast_applied"):
                    try:
                        raw_cloud = sr.get("cloud_coverage")
                        cloud = float(raw_cloud) if raw_cloud is not None else None
                        if cloud is not None and not math.isfinite(cloud):
                            cloud = None
                    except (TypeError, ValueError, OverflowError):
                        cloud = None
                    if cloud is None:
                        sensitivity_hours["condition_only"] += 1
                    else:
                        sensitivity_hours["numeric_cloud"] += 1
                        cloud = max(0.0, min(100.0, cloud))
                else:
                    sensitivity_hours["missing_weather"] += 1
                # No fabricated cloud values: rescale the observed applied
                # factor for condition-only rows; missing weather stays neutral.
                if cloud is not None:
                    moderate = max(0.08, 1.0 - cloud / 150.0)
                    lighter = max(0.08, 1.0 - cloud / 200.0)
                    very_light = max(0.08, 1.0 - cloud / 250.0)
                elif sr.get("weather_forecast_applied"):
                    loss = max(0.0, 1.0 - original)
                    moderate = max(0.08, 1.0 - loss * 115.0 / 150.0)
                    lighter = max(0.08, 1.0 - loss * 115.0 / 200.0)
                    very_light = max(0.08, 1.0 - loss * 115.0 / 250.0)
                else:
                    moderate = lighter = very_light = 1.0
                values = {
                    "production_factor": original,
                    "moderate_factor": moderate,
                    "lighter_factor": lighter,
                    "very_light_factor": very_light,
                    "unattenuated_baseline": 1.0,
                }
                for key, factor in values.items():
                    sensitivity[key] += base * cal * factor / 1000.0
                if base >= 100.0:
                    sensitivity_daylight.append({
                        "hour": sr.get("hour"),
                        "cloud_percent": round(cloud, 1) if cloud is not None else None,
                        "production_factor": round(original, 3),
                        "moderate_factor": round(moderate, 3),
                        "lighter_factor": round(lighter, 3),
                        "very_light_factor": round(very_light, 3),
                        "baseline_w": round(base, 1),
                    })
            attenuation_sensitivity = {
                "target_date": target_date.isoformat(),
                "status": "available" if sensitivity_hours["numeric_cloud"] or sensitivity_hours["condition_only"] else "no_weather_evidence",
                "weather_factor_formula": "max(0.08, 1 - cloud_percent / 115)",
                "method": "read_only_same_hourly_baseline_and_calibration",
                "numeric_cloud_hours": sensitivity_hours["numeric_cloud"],
                "condition_only_hours": sensitivity_hours["condition_only"],
                "missing_weather_hours": sensitivity_hours["missing_weather"],
                "invalid_rows": sensitivity_hours["invalid_rows"],
                "production_pipeline_kwh": round(sensitivity["production_factor"], 2),
                "moderate_kwh": round(sensitivity["moderate_factor"], 2),
                "lighter_kwh": round(sensitivity["lighter_factor"], 2),
                "very_light_kwh": round(sensitivity["very_light_factor"], 2),
                "unattenuated_kwh": round(sensitivity["unattenuated_baseline"], 2),
                "daylight_sample": sensitivity_daylight[:24],
                "warning": "Sensitivity only, not validated against actual irradiance or future production; does not replace the production forecast.",
                "production_applied": False,
                "control_permission": False,
            }
            # v16.0.269: compare alternate baselines using EXACTLY the
            # same target-hour weather factors and calibration as production.
            # Diagnostic only; no production forecast or control changes.
            baseline_counterfactual_rows = []
            baseline_counterfactual_totals = {
                "current_kwh": 0.0, "equal_day_kwh": 0.0,
                "interval_weighted_kwh": 0.0,
            }
            missing_alternative_hours = []
            invalid_pipeline_hours = []
            for forecast_row in rows:
                hour = forecast_row.get("hour")
                try:
                    hour = int(hour)
                    baseline = float(forecast_row["baseline_solar_power_w"])
                    weather_factor = float(forecast_row["weather_factor"])
                    cal_value = forecast_row.get("shadow_calibration_multiplier")
                    calibration = float(cal_value) if cal_value is not None else 1.0
                    if not all(math.isfinite(v) for v in (baseline, weather_factor, calibration)):
                        raise ValueError("nonfinite forecast inputs")
                except (TypeError, ValueError, OverflowError, KeyError):
                    invalid_pipeline_hours.append(hour)
                    continue
                audit = solar_baseline_audit(target_date, hour)
                if audit is None:
                    missing_alternative_hours.append(hour)
                current = max(0.0, baseline) * weather_factor * calibration / 1000.0
                equal = (max(0.0, float(audit["equal_day_w"])) * weather_factor * calibration / 1000.0
                         if audit is not None else None)
                weighted = (max(0.0, float(audit["interval_weighted_w"])) * weather_factor * calibration / 1000.0
                            if audit is not None else None)
                baseline_counterfactual_totals["current_kwh"] += current
                if equal is not None:
                    baseline_counterfactual_totals["equal_day_kwh"] += equal
                if weighted is not None:
                    baseline_counterfactual_totals["interval_weighted_kwh"] += weighted
                baseline_counterfactual_rows.append({
                    "hour": hour,
                    "weather_factor": round(weather_factor, 3),
                    "calibration_multiplier": round(calibration, 3),
                    "current_kwh": round(current, 4),
                    "equal_day_kwh": round(equal, 4) if equal is not None else None,
                    "interval_weighted_kwh": round(weighted, 4) if weighted is not None else None,
                    "historical_days": audit["historical_days"] if audit else 0,
                    "snapshots": audit["snapshots"] if audit else 0,
                })
            baseline_counterfactual = {
                "target_date": target_date.isoformat(),
                "status": ("available" if len(baseline_counterfactual_rows) == len(rows)
                           and not missing_alternative_hours and not invalid_pipeline_hours
                           else "incomplete_evidence"),
                "method": "same_hourly_weather_and_calibration_read_only",
                "current_kwh": round(baseline_counterfactual_totals["current_kwh"], 3)
                    if len(baseline_counterfactual_rows) == len(rows) else None,
                "equal_day_kwh": round(baseline_counterfactual_totals["equal_day_kwh"], 3)
                    if not missing_alternative_hours and not invalid_pipeline_hours
                    and len(baseline_counterfactual_rows) == len(rows) else None,
                "interval_weighted_kwh": round(baseline_counterfactual_totals["interval_weighted_kwh"], 3)
                    if not missing_alternative_hours and not invalid_pipeline_hours
                    and len(baseline_counterfactual_rows) == len(rows) else None,
                "missing_alternative_hours": missing_alternative_hours,
                "invalid_pipeline_hours": invalid_pipeline_hours,
                "hourly": baseline_counterfactual_rows,
                "warning": ("Sensitivity to historical sample weighting only. Not a validated "
                            "production forecast. Same hourly weather and calibration; "
                            "interval weighting caps gaps at 15 minutes."),
                "production_applied": False,
                "control_permission": False,
            }
            # v16.0.270: read-only cross-product of historical baseline methods
            # and observed cloud attenuation scenarios. Production untouched.
            combined_models = ("current_snapshot", "equal_day", "interval_weighted")
            combined_scenarios = ("current_weather", "moderate_150", "lighter_200", "very_light_250")
            combined_totals = {model: {scenario: 0.0 for scenario in combined_scenarios}
                               for model in combined_models}
            combined_hours = []
            combined_missing = []
            combined_invalid = []
            for cr in rows:
                hour = cr.get("hour")
                try:
                    hour = int(hour)
                    base = float(cr["baseline_solar_power_w"])
                    applied = float(cr["weather_factor"])
                    cal_raw = cr.get("shadow_calibration_multiplier")
                    cal = float(cal_raw) if cal_raw is not None else 1.0
                    if not all(math.isfinite(v) for v in (base, applied, cal)):
                        raise ValueError("nonfinite")
                    if base < 0 or not 0 <= applied <= 1 or cal < 0:
                        raise ValueError("invalid range")
                except (ValueError, TypeError, OverflowError, KeyError):
                    combined_invalid.append(hour)
                    continue
                audit = solar_baseline_audit(target_date, hour)
                if audit is None:
                    combined_missing.append(hour)
                    continue
                cloud = None
                if cr.get("weather_forecast_applied"):
                    try:
                        raw_cloud = cr.get("cloud_coverage")
                        if raw_cloud is not None:
                            cloud = float(raw_cloud)
                            if not math.isfinite(cloud):
                                cloud = None
                    except (TypeError, ValueError, OverflowError):
                        cloud = None
                if cloud is not None:
                    cloud = max(0.0, min(100.0, cloud))
                    factors = {"current_weather": applied,
                               "moderate_150": max(0.08, 1.0-cloud/150.0),
                               "lighter_200": max(0.08, 1.0-cloud/200.0),
                               "very_light_250": max(0.08, 1.0-cloud/250.0)}
                elif cr.get("weather_forecast_applied"):
                    loss = max(0.0, 1.0-applied)
                    factors = {"current_weather": applied,
                               "moderate_150": max(0.08, 1.0-loss*115.0/150.0),
                               "lighter_200": max(0.08, 1.0-loss*115.0/200.0),
                               "very_light_250": max(0.08, 1.0-loss*115.0/250.0)}
                else:
                    factors = {scenario: 1.0 for scenario in combined_scenarios}
                baselines = {"current_snapshot": base,
                             "equal_day": float(audit["equal_day_w"]),
                             "interval_weighted": float(audit["interval_weighted_w"])}
                if not all(math.isfinite(v) and v >= 0 for v in baselines.values()):
                    combined_invalid.append(hour)
                    continue
                for model, power in baselines.items():
                    for scenario, factor in factors.items():
                        combined_totals[model][scenario] += power*factor*cal/1000.0
                combined_hours.append({"hour": hour,
                                       "cloud_percent": round(cloud,1) if cloud is not None else None,
                                       "weather_matched": bool(cr.get("weather_forecast_applied")),
                                       "historical_days": audit["historical_days"],
                                       "snapshots": audit["snapshots"]})
            combined_day_hours = int((
                dt_util.as_utc(dt_util.start_of_local_day(target_date + timedelta(days=1))) -
                dt_util.as_utc(dt_util.start_of_local_day(target_date))
            ).total_seconds() / 3600)
            combined_complete = (combined_day_hours == 24 and len(combined_hours) == 24
                                 and not combined_missing and not combined_invalid)
            combined_baseline_weather = {
                "status": "available" if combined_complete else "incomplete_evidence",
                "target_date": target_date.isoformat(),
                "method": "same_hourly_inputs_and_calibration_cross_product_read_only",
                "matrix_kwh": ({model: {scenario: round(value,3) for scenario,value in scenarios.items()}
                                for model,scenarios in combined_totals.items()} if combined_complete else None),
                "missing_baseline_hours": combined_missing,
                "invalid_hours": combined_invalid,
                "hours_evaluated": len(combined_hours),
                "numeric_cloud_hours": sum(row["cloud_percent"] is not None for row in combined_hours),
                "condition_only_hours": sum(row["weather_matched"] and row["cloud_percent"] is None for row in combined_hours),
                "missing_weather_hours": sum(not row["weather_matched"] for row in combined_hours),
                "production_applied": False,
                "control_permission": False,
                "warning": "Sensitivity comparison, not validated irradiance or a recommended production forecast."
            }
            # v16.0.271: one coherent experimental forecast candidate.
            # Equal historical day means + moderate cloud attenuation (÷200).
            # Do not apply historical adaptive bias without verified training
            # outcomes; retain it separately as a shadow diagnostic.
            candidate_energy = None
            candidate_source = "unavailable"
            candidate_rows = [r for r in hourly if row_local_time(r) is not None
                              and row_local_time(r).date() == target_date]
            # Compare the two forecast paths on the same complete local calendar
            # day, which can contain 23, 24, or 25 physical hours.
            target_start_utc = dt_util.as_utc(dt_util.start_of_local_day(target_date))
            target_end_utc = dt_util.as_utc(dt_util.start_of_local_day(target_date + timedelta(days=1)))
            expected_target_hours = int((target_end_utc - target_start_utc).total_seconds() / 3600)
            candidate_hours_complete = (
                len(candidate_rows) == expected_target_hours
                and len({dt_util.as_utc(row_local_time(r)) for r in candidate_rows}) == expected_target_hours
            )
            # The historical cross-product's current_snapshot total is a
            # separate counterfactual and must not be labelled current pipeline.
            legacy_comparison_kwh = None
            if candidate_hours_complete and all(r.get("legacy_solar_power_w") is not None for r in candidate_rows):
                legacy_comparison_kwh = round(sum(r["legacy_solar_power_w"] for r in candidate_rows) / 1000.0, 3)
            if forecast_mode == "v2" and candidate_hours_complete and all(r.get("v2_solar_power_w") is not None for r in candidate_rows):
                candidate_energy = round(sum(r["v2_solar_power_w"] for r in candidate_rows) / 1000.0, 3)
                candidate_source = "active_v2_hourly"
            # A complete historical baseline is not a weather-qualified
            # forecast. Do not advertise it as a validated V2 candidate when
            # tomorrow has no matched weather hours. Production is untouched.
            matched_candidate_weather = sum(bool(r.get("weather_forecast_applied")) for r in candidate_rows)
            if candidate_source == "active_v2_hourly" and matched_candidate_weather == 0:
                candidate_energy = None
                candidate_source = "missing_weather_evidence"
            # Never substitute a read-only sensitivity counterfactual for
            # the active V2 forecast. Incomplete evidence remains unavailable.
            guard_counts = {}
            for forecast_hour in candidate_rows:
                for reason in forecast_hour.get("v2_guard_reasons") or []:
                    guard_counts[reason] = guard_counts.get(reason, 0) + 1
            baseline_fallback_hours = sum(
                1 for forecast_hour in candidate_rows
                if forecast_hour.get("v2_baseline_days") is None
            )
            # Explain the production-path gap using only already-calculated
            # hourly rows. No new weather queries or calibration passes.
            # This is an accounting decomposition, not an accuracy claim.
            path_audit = {
                "legacy_kwh": legacy_comparison_kwh,
                "v2_kwh": candidate_energy if candidate_source == "active_v2_hourly" else None,
                "baseline_fallback_hours": baseline_fallback_hours,
                "local_day_hours_expected": expected_target_hours,
                "local_day_hours_observed": len(candidate_rows),
                "complete_local_day": candidate_hours_complete,
                "guard_hours_by_reason": guard_counts,
                "hourly_evidence": [],
            }
            for forecast_hour in candidate_rows:
                legacy_w = forecast_hour.get("legacy_solar_power_w")
                v2_w = forecast_hour.get("v2_solar_power_w")
                effective_w = v2_w if v2_w is not None else legacy_w
                path_audit["hourly_evidence"].append({
                    "hour": forecast_hour.get("hour"),
                    "legacy_w": legacy_w,
                    "v2_w": v2_w,
                    "old_v2_with_legacy_ceilings_w": forecast_hour.get("v2_legacy_ceiling_counterfactual_w"),
                    "old_ceiling_guards": forecast_hour.get("v2_legacy_ceiling_counterfactual_guards") or [],
                    "effective_w": effective_w,
                    "baseline_days": forecast_hour.get("v2_baseline_days"),
                    "baseline_w": forecast_hour.get("v2_baseline_power_w"),
                    "pre_guard_w": forecast_hour.get("v2_pre_guard_power_w"),
                    "cloud_factor": forecast_hour.get("v2_cloud_factor"),
                    "weather_factor": forecast_hour.get("weather_factor"),
                    "cloud_coverage": forecast_hour.get("cloud_coverage"),
                    "condition": forecast_hour.get("condition"),
                    "guards": forecast_hour.get("v2_guard_reasons") or [],
                })
            def _audit_kwh(field):
                values = [r.get(field) for r in candidate_rows]
                if not candidate_hours_complete or any(v is None for v in values):
                    return None
                return round(sum(values) / 1000.0, 3)

            old_v2_kwh = _audit_kwh("v2_legacy_ceiling_counterfactual_w")
            new_v2_kwh = path_audit["v2_kwh"]
            path_audit["legacy_ceiling_removal_comparison"] = {
                "status": "available_read_only" if old_v2_kwh is not None and new_v2_kwh is not None else "incomplete_evidence",
                "target_date": target_date.isoformat(),
                "old_v2_with_legacy_ceilings_kwh": old_v2_kwh,
                "new_v2_without_legacy_ceilings_kwh": new_v2_kwh,
                "difference_kwh": round(new_v2_kwh - old_v2_kwh, 3) if old_v2_kwh is not None and new_v2_kwh is not None else None,
                "same_hourly_baseline_and_weather": True,
                "read_only_old_model": True,
                "production_applied": False,
                "note": "Current live input counterfactual; not a frozen pre-day accuracy comparison",
            }
            path_audit["baseline_kwh"] = _audit_kwh("v2_baseline_power_w")
            path_audit["pre_guard_kwh"] = _audit_kwh("v2_pre_guard_power_w")
            path_audit["weather_change_kwh"] = (
                round(path_audit["pre_guard_kwh"] - path_audit["baseline_kwh"], 3)
                if path_audit["pre_guard_kwh"] is not None and path_audit["baseline_kwh"] is not None else None
            )
            path_audit["guard_change_kwh"] = (
                round(path_audit["v2_kwh"] - path_audit["pre_guard_kwh"], 3)
                if path_audit["v2_kwh"] is not None and path_audit["pre_guard_kwh"] is not None else None
            )
            # Read-only cloud attenuation comparison on the same V2 hourly baseline.
            cloud_test = {"status": "incomplete_evidence", "target_date": target_date.isoformat(),
                          "baseline_kwh": path_audit["baseline_kwh"], "current_v2_kwh": path_audit["v2_kwh"],
                          "candidate_a_kwh": None, "candidate_b_kwh": None,
                          "method": "same_v2_baseline_numeric_cloud_guard_ratio",
                          "candidate_a_divisor": 170, "candidate_b_divisor": 200,
                          "hours": [], "production_applied": False, "control_permission": False,
                          "note": "Read-only current snapshot, not frozen validation."}
            if forecast_mode == "v2" and candidate_hours_complete:
                sums = [0.0, 0.0]
                complete = True
                for hour in candidate_rows:
                    try:
                        if not hour.get("weather_forecast_applied"):
                            raise ValueError("missing weather")
                        vals = [hour.get(k) for k in ("v2_baseline_power_w", "v2_pre_guard_power_w",
                            "v2_solar_power_w", "cloud_coverage")]
                        if any(v is None for v in vals):
                            raise ValueError("missing numeric evidence")
                        base, pre, final, cloud = map(float, vals)
                        if not all(math.isfinite(v) for v in (base, pre, final, cloud)) or not 0 <= cloud <= 100:
                            raise ValueError("invalid numeric evidence")
                        original = max(0.08, 1.0-cloud/150.0)
                        condition_ratio = min(1.0,max(0.0,pre/(base*original))) if base*original>0 else 1.0
                        guard_ratio = min(1.0,max(0.0,final/pre)) if pre>0 else 1.0
                        estimates = [round(base*max(0.08,1.0-cloud/d)*condition_ratio*guard_ratio,1) for d in (170.,200.)]
                        for i in range(2): sums[i] += estimates[i]/1000.0
                        cloud_test["hours"].append({"time":hour.get("time"), "cloud_percent":cloud,
                            "baseline_w":base,"current_w":final,"candidate_a_w":estimates[0],
                            "candidate_b_w":estimates[1],"guard_ratio":round(guard_ratio,4)})
                    except (TypeError,ValueError,OverflowError):
                        complete = False
                if complete:
                    cloud_test["candidate_a_kwh"] = round(sums[0],3)
                    cloud_test["candidate_b_kwh"] = round(sums[1],3)
                    cloud_test["status"] = "available_read_only"
            path_audit["v21_cloud_sensitivity"] = cloud_test
            # V3 experimental alternative: non-linear cloud response with a
            # diffuse-light floor. Uses the SAME hourly historical V2 baseline
            # and weather evidence, but produces a genuinely different kWh
            # prediction. This is an uncalibrated model hypothesis, not an
            # accuracy claim. Production V2 and control remain unchanged.
            v3 = {
                "status": "incomplete_evidence", "target_date": target_date.isoformat(),
                "model": "nonlinear_cloud_diffuse_floor_v2",
                "formula": "0.40 + 0.60 * (1 - cloud_fraction) ** 0.80",
                "diffuse_floor": 0.40, "cloud_exponent": 0.80,
                "v2_reference_kwh": path_audit["v2_kwh"],
                "candidate_kwh": None, "delta_kwh": None,
                "hours_evaluated": 0, "production_applied": False,
                "control_permission": False, "accuracy_validated": False,
                "comparison_type": "live_same_inputs_not_frozen_accuracy",
                "note": "Revised V3 cloud response (40% floor); adverse-weather and final guard ratios preserved as read-only proxies. Requires forward validation.",
            }
            if forecast_mode == "v2" and candidate_hours_complete:
                total = 0.0
                v3_cloud_evidence_valid = True
                v3_hours = []
                for hour in candidate_rows:
                    try:
                        if not hour.get("weather_forecast_applied"):
                            raise ValueError("missing forecast weather")
                        values = [hour.get(k) for k in (
                            "v2_baseline_power_w", "v2_pre_guard_power_w",
                            "v2_solar_power_w", "cloud_coverage")]
                        if any(v is None for v in values):
                            raise ValueError("missing numeric evidence")
                        base, pre, final, cloud = map(float, values)
                        if not all(math.isfinite(x) for x in (base, pre, final, cloud)) or not 0 <= cloud <= 100 or base < 0:
                            raise ValueError("invalid evidence")
                        v2_cloud = max(0.08, 1.0 - cloud / 150.0)
                        condition_ratio = min(1.0, max(0.0, pre / (base * v2_cloud))) if base * v2_cloud > 0 else 1.0
                        guard_ratio = min(1.0, max(0.0, final / pre)) if pre > 0 else 1.0
                        v3_cloud = 0.40 + 0.60 * (1.0 - cloud / 100.0) ** 0.80
                        v3_power = base * v3_cloud * condition_ratio * guard_ratio
                        total += v3_power / 1000.0
                        v3_hours.append({"time": hour.get("time"), "candidate_w": round(v3_power, 3),
                                         "v2_reference_w": round(final, 3)})
                        v3["hours_evaluated"] += 1
                    except (ValueError, TypeError, OverflowError):
                        v3_cloud_evidence_valid = False
                        break
                if v3_cloud_evidence_valid and v3["hours_evaluated"] == len(candidate_rows):
                    v3["candidate_kwh"] = round(total, 3)
                    v3["delta_kwh"] = round(total - float(path_audit["v2_kwh"]), 3)
                    v3["status"] = "candidate_available"
                    v3["hours"] = v3_hours
            path_audit["v3_forecast_candidate"] = v3
            # v16.0.593: independent read-only decomposition of the same V2
            # current target-day hourly evidence. No production model mutation.
            attenuation_audit = {
                "status": "incomplete_evidence",
                "target_date": target_date.isoformat(),
                "comparison_type": "current_input_sensitivity_not_frozen_accuracy",
                "baseline_kwh": path_audit["baseline_kwh"],
                "current_v2_kwh": path_audit["v2_kwh"],
                "cloud_only_kwh": None,
                "after_adverse_condition_kwh": path_audit["pre_guard_kwh"],
                "cloud_only_minus_current_kwh": None,
                "cloud_reduction_kwh": None,
                "adverse_condition_reduction_kwh": None,
                "final_guard_reduction_kwh": None,
                "hours_with_adverse_reduction": 0,
                "hours_with_missing_evidence": 0,
                "hours": [],
                "production_applied": False,
                "control_permission": False,
                "accuracy_validated": False,
                "note": "Same-hour read-only decomposition; not a historical reconstruction or frozen candidate.",
            }
            if forecast_mode == "v2" and candidate_hours_complete:
                cloud_total = 0.0
                valid_hours = True
                for hour in candidate_rows:
                    baseline = hour.get("v2_baseline_power_w")
                    cloud_only = hour.get("v2_after_cloud_before_condition_w")
                    after_condition = hour.get("v2_pre_guard_power_w")
                    final_power = hour.get("v2_solar_power_w")
                    if any(value is None for value in (baseline, cloud_only, after_condition, final_power)):
                        attenuation_audit["hours_with_missing_evidence"] += 1
                        valid_hours = False
                        continue
                    try:
                        b, c, a, f = (float(value) for value in
                                       (baseline, cloud_only, after_condition, final_power))
                        if not all(math.isfinite(value) and value >= 0 for value in (b,c,a,f)):
                            raise ValueError("nonfinite or negative hourly power")
                    except (TypeError, ValueError, OverflowError):
                        attenuation_audit["hours_with_missing_evidence"] += 1
                        valid_hours = False
                        continue
                    cloud_total += c / 1000.0
                    if c > a + 0.05:
                        attenuation_audit["hours_with_adverse_reduction"] += 1
                    attenuation_audit["hours"].append({
                        "hour": hour.get("hour"),
                        "baseline_w": round(b, 1),
                        "after_numeric_cloud_w": round(c, 1),
                        "after_adverse_weather_w": round(a, 1),
                        "final_v2_w": round(f, 1),
                        "cloud_reduction_w": round(b-c, 1),
                        "adverse_reduction_w": round(c-a, 1),
                        "final_guard_reduction_w": round(a-f, 1),
                    })
                if valid_hours and len(attenuation_audit["hours"]) == expected_target_hours:
                    attenuation_audit["status"] = "available_read_only"
                    attenuation_audit["cloud_only_kwh"] = round(cloud_total, 3)
                    if attenuation_audit["baseline_kwh"] is not None:
                        attenuation_audit["cloud_reduction_kwh"] = round(
                            attenuation_audit["baseline_kwh"] - cloud_total, 3)
                    if attenuation_audit["after_adverse_condition_kwh"] is not None:
                        attenuation_audit["adverse_condition_reduction_kwh"] = round(
                            cloud_total - attenuation_audit["after_adverse_condition_kwh"], 3)
                    if attenuation_audit["current_v2_kwh"] is not None:
                        attenuation_audit["cloud_only_minus_current_kwh"] = round(
                            cloud_total - attenuation_audit["current_v2_kwh"], 3)
                        attenuation_audit["final_guard_reduction_kwh"] = round(
                            attenuation_audit["after_adverse_condition_kwh"] -
                            attenuation_audit["current_v2_kwh"], 3)
            path_audit["v2_attenuation_investigation"] = attenuation_audit

            forecast_correction_candidate = {
                "status": "production_candidate_opt_in" if candidate_source == "active_v2_hourly" else "incomplete_evidence",
                "target_date": target_date.isoformat(),
                "candidate_kwh": candidate_energy,
                "candidate_source": candidate_source,
                "current_pipeline_kwh": legacy_comparison_kwh,
                "current_pipeline_source": "same_local_day_legacy_path" if legacy_comparison_kwh is not None else "unavailable",
                "v2_guard_hours_by_reason": guard_counts,
                "v2_baseline_fallback_hours": baseline_fallback_hours,
                "v2_calculation_path_audit": path_audit,
                "read_only_current_snapshot_kwh": (
                    round(combined_totals["current_snapshot"]["current_weather"], 3)
                    if combined_complete else None
                ),
                "historical_baseline_method": "canonical_energy_reconciled_recent_p80_hourly_envelope",
                "cloud_attenuation_method": "numeric_cloud_150_or_known_condition_on_reconciled_baseline",
                "site_bias_multiplier": 1.0,
                "bias_calibration_status": "disabled_pending_verified_out_of_sample_evidence",
                "historical_days_minimum": min(
                    (h["historical_days"] for h in combined_hours), default=0
                ),
                "active_engine_mode": forecast_mode,
                # Use the same physical local-day rows as the V2/Legacy
                # comparison. A DST transition can have 23 or 25 hours.
                "weather_hours": sum(bool(h.get("weather_forecast_applied")) for h in candidate_rows),
                "weather_hours_expected": expected_target_hours,
                "numeric_cloud_hours": sum(
                    bool(h.get("weather_forecast_applied")) and h.get("cloud_coverage") is not None
                    for h in candidate_rows
                ),
                "warning": ("No matched weather for the target day: the legacy number is a historical fallback, not a reliable weather-adjusted forecast. Do not use for automated planning without review." if matched_candidate_weather == 0 else "V2 is unvalidated; known conditions use the reconciled baseline when numeric cloud is missing. Explicit opt-in only."),
                "production_applied": False,
                "control_permission": False,
            }
            # v16.0.256: read-only hourly forecast pipeline evidence. This is
            # derived from the existing rows; no second forecast is calculated.
            hourly_pipeline_audit = []
            for audit_row in rows:
                def audit_number(value):
                    try:
                        number = float(value)
                        return round(number, 3) if math.isfinite(number) else None
                    except (ValueError, TypeError, OverflowError):
                        return None
                # Read-only local/UTC and astronomical boundary evidence.
                # Never change or filter the forecast power values here.
                hour_utc = hour_local = daylight_overlap = None
                daylight_fraction = guarded_candidate_w = removed_w = None
                try:
                    parsed_hour = dt_util.parse_datetime(str(audit_row.get("time") or ""))
                    if parsed_hour is not None:
                        utc_hour = dt_util.as_utc(parsed_hour)
                        hour_utc = utc_hour.isoformat()
                        hour_local = dt_util.as_local(utc_hour).isoformat()
                        if sunrise_utc is not None and sunset_utc is not None:
                            daylight_overlap = bool(utc_hour < sunset_utc and utc_hour + timedelta(hours=1) > sunrise_utc)
                            # Read-only counterfactual: overlap of the hourly
                            # average-power bucket with astronomical daylight.
                            # This is NOT a physical irradiance model and is
                            # deliberately never used for production/control.
                            overlap_seconds = max(0.0, (min(utc_hour + timedelta(hours=1), sunset_utc) - max(utc_hour, sunrise_utc)).total_seconds())
                            daylight_fraction = min(1.0, overlap_seconds / 3600.0)
                            original = audit_number(audit_row.get("solar_power_w"))
                            if original is not None:
                                guarded_candidate_w = round(max(0.0, original) * daylight_fraction, 3)
                                removed_w = round(max(0.0, original) - guarded_candidate_w, 3)
                except (ValueError, TypeError, OverflowError):
                    pass
                hourly_pipeline_audit.append({
                    "time": audit_row.get("time"),
                    "time_utc": hour_utc,
                    "time_local": hour_local,
                    "intersects_astronomical_daylight": daylight_overlap,
                    "daylight_fraction": audit_number(daylight_fraction),
                    "daylight_guard_candidate_w": guarded_candidate_w,
                    "daylight_guard_removed_w": removed_w,
                    "baseline_w": audit_number(audit_row.get("baseline_solar_power_w")),
                    "weather_factor": audit_number(audit_row.get("weather_factor")),
                    "weather_adjusted_w": audit_number(audit_row.get("raw_solar_power_w")),
                    "calibration_multiplier": audit_number(audit_row.get("shadow_calibration_multiplier")),
                    "calibration_source": audit_row.get("calibration_source"),
                    "final_w": audit_number(audit_row.get("solar_power_w")),
                    "v21_without_persistent_w": audit_number(audit_row.get("v21_without_persistent_w")),
                    "v21_without_legacy_w": audit_number(audit_row.get("v21_without_legacy_w")),
                    "v21_diffuse_candidate_w": audit_number(audit_row.get("v21_diffuse_candidate_w")),
                    "v21_independent_radiation_w": audit_number(audit_row.get("v21_independent_radiation_w")),
                    "weather_matched": bool(audit_row.get("weather_forecast_applied")),
                    "cloud_percent": audit_number(audit_row.get("cloud_coverage")),
                    "sample_count": audit_row.get("sample_count"),
                })
            hourly_pipeline_evidence = {
                "target_date": target_date.isoformat(),
                "hours": hourly_pipeline_audit,
                "sunrise_utc": sunrise_utc.isoformat() if sunrise_utc is not None else None,
                "sunset_utc": sunset_utc.isoformat() if sunset_utc is not None else None,
                "sunrise_local": dt_util.as_local(sunrise_utc).isoformat() if sunrise_utc is not None else None,
                "sunset_local": dt_util.as_local(sunset_utc).isoformat() if sunset_utc is not None else None,
                "astronomy_failure": daylight_failure,
                "source": "existing_forecast_hourly_rows",
                "daylight_guard_status": "read_only_counterfactual_not_production",
                "daylight_guard_method": "hourly_daylight_overlap_fraction_not_irradiance",
                "daylight_guard_original_kwh": round(sum(float(r["final_w"]) for r in hourly_pipeline_audit if r.get("final_w") is not None) / 1000, 3),
                "daylight_guard_candidate_kwh": round(sum(float(r["daylight_guard_candidate_w"]) for r in hourly_pipeline_audit if r.get("daylight_guard_candidate_w") is not None) / 1000, 3),
                "daylight_guard_missing_hours": sum(r.get("daylight_guard_candidate_w") is None for r in hourly_pipeline_audit),
                "historical_power_source": "historical_hourly_recorder_power_samples",
                "historical_entity_id": None,
                "source_note": "The model uses historical solar power samples; the originating entity is not proven by this diagnostic. Do not infer it from daily energy mappings.",
                "method": evidence_method,
                "read_only": True,
            }
            # v16.0.418: evidence-gated hourly accuracy audit.  Tomorrow's
            # mutable hourly forecast is NOT a frozen day-ahead prediction,
            # and daily actuals cannot establish hourly accuracy.  Never
            # manufacture a comparison from either source.
            hourly_pipeline_evidence["hourly_accuracy_validation"] = {
                "status": "awaiting_frozen_hourly_pairs",
                "target_date": target_date.isoformat(),
                "frozen_forecast_hours": 0,
                "paired_measured_hours": 0,
                "original_mae_w": None,
                "guarded_mae_w": None,
                "original_daily_error_kwh": None,
                "guarded_daily_error_kwh": None,
                "production_applied": False,
                "control_permission": False,
                "reason": "The existing tomorrow-hourly audit is a live forecast, not a persisted pre-day hourly snapshot. Daily measured totals are not hourly observations. No defensible out-of-sample hourly error can be calculated yet.",
                "required_evidence": [
                    "Immutable hourly forecast captured before the target local day",
                    "Immutable daylight-guard candidate for those same hour buckets",
                    "Recorder measured PV energy for the same local hourly intervals",
                    "Matching entity provenance and UTC timestamps, including DST days",
                ],
            }
            # Calendar-day automation values. Keep these on the daily row so
            # Home Assistant entities can expose the exact same Forecast Engine
            # evidence without creating a second forecast path.
            remaining_solar = None
            if day_offset == 0:
                remaining_end = dt_util.start_of_local_day(target_date + timedelta(days=1))
                # Remaining PV is physically limited to daylight. Use the same
                # astronomical evidence already computed for this target day;
                # do not change the hourly production forecast or frozen evidence.
                if daylight_available:
                    if dt_util.as_utc(now) >= sunset_utc:
                        remaining_solar = 0.0
                    else:
                        daylight_start = max(
                            (now, dt_util.as_local(sunrise_utc)), key=dt_util.as_utc
                        )
                        remaining_solar = energy_between(
                            daylight_start, dt_util.as_local(sunset_utc), "solar_power_w"
                        )
                else:
                    # Preserve the existing behavior if sun events are unavailable.
                    remaining_solar = energy_between(
                        now, remaining_end, "solar_power_w"
                    )
            energy_balance = round(float(expected_solar) - float(expected_load), 2)

            daily_forecast.append({
                "date": target_date.isoformat(),
                "label": "Today" if day_offset == 0 else "Tomorrow" if day_offset == 1 else target_date.strftime("%A"),
                # Diagnostic trace of the *actual* model stages, not a second forecast.
                # None means that Zeus has no explicit evidence for that field.
                "solar_forecast_diagnostics": {
                    "shadow_cloud_comparison": shadow_diagnostics,
                    "attenuation_sensitivity": attenuation_sensitivity,
                    "baseline_counterfactual": baseline_counterfactual,
                    "combined_baseline_weather": combined_baseline_weather,
                    "forecast_correction_candidate": forecast_correction_candidate,
                    "baseline_sampling_audit": {
                        "method": "read_only_equal_day_and_capped_interval_weights",
                        "current_snapshot_trimmed_kwh": baseline_trace,
                        "equal_day_kwh": round(sum((solar_baseline_audit(target_date, h) or {}).get("equal_day_w", 0) for h in range(24)) / 1000.0, 3),
                        "interval_weighted_kwh": round(sum((solar_baseline_audit(target_date, h) or {}).get("interval_weighted_w", 0) for h in range(24)) / 1000.0, 3),
                        "hourly": [
                            {"hour": h,
                             "current_w": next((r.get("baseline_solar_power_w") for r in rows if r.get("hour") == h), None),
                             **(solar_baseline_audit(target_date, h) or {"equal_day_w": None, "interval_weighted_w": None, "historical_days": 0, "snapshots": 0, "weekday_only": False})}
                            for h in range(24)
                        ],
                        "notes": "Read-only; capped 15-minute interval weighting, not full Recorder time integration. No change to production.",
                    },
                    "hourly_pipeline_audit": hourly_pipeline_evidence,
                    "historical_baseline_kwh": energy(rows, "baseline_solar_power_w"),
                    "weather_adjusted_raw_kwh": energy(rows, "raw_solar_power_w"),
                    "calibrated_hourly_kwh": energy(rows, "solar_power_w"),
                    "final_calendar_day_kwh": round(max(expected_solar, 0.0), 2),
                    "weather_applied": bool(weather_applied),
                    "weather_granularity": forecast_granularity if weather_applied else None,
                    "weather_hour_count": sum(1 for r in rows if r.get("weather_forecast_applied")),
                    "average_weather_factor": round(sum(float(r.get("weather_factor") or 1.0) for r in rows if r.get("weather_forecast_applied")) / max(1, sum(1 for r in rows if r.get("weather_forecast_applied"))), 3) if weather_applied else None,
                    "calibration_source": "v2_unverified_calibration_disabled" if forecast_mode == "v2" else "contextual" if any(r.get("calibration_source") == "weather_context" for r in rows) else "global",
                    "global_calibration_percent": 0.0 if forecast_mode == "v2" else adaptive.get("applied_correction_percent"),
                    "hourly_sampled_count": sum(1 for r in rows if r.get("baseline_solar_power_w") is not None),
                    "historical_completed_day_median_kwh": measured_solar_baseline,
                    "daylight_baseline_hours": len(daylight_rows) if daylight_available else None,
                    "daylight_weather_matched_hours": len(matched_daylight) if daylight_available else None,
                    "daylight_energy_coverage_percent": round(100 * matched_baseline_wh / baseline_daylight_wh, 1) if daylight_available and baseline_daylight_wh > 0 else None,
                    "unmatched_daylight_hours": [str(r.get("hour")) for r in daylight_rows if not r.get("weather_forecast_applied")] if daylight_available else None,
                    "daylight_method": "astronomical_sunrise_sunset_hourly_overlap" if daylight_available else "unavailable_sunrise_sunset",
                    "daylight_failure_stage": daylight_failure,
                    "daylight_parsed_hour_count": daylight_parsed_hours,
                    "daylight_target_date": target_date.isoformat(),
                    "daylight_astronomy_available": sunrise_utc is not None and sunset_utc is not None,
                    "effective_weather_energy_ratio": round(raw_trace / baseline_trace, 3) if baseline_trace > 0 else None,
                    "weather_energy_change_kwh": round(raw_trace - baseline_trace, 2),
                    "hourly_calibration_change_kwh": 0.0 if forecast_mode == "v2" else round(calibrated_trace - raw_trace, 2),
                    "v2_model_change_from_weather_adjusted_raw_kwh": round(calibrated_trace - raw_trace, 2) if forecast_mode == "v2" else None,
                    "calibration_scope": "Learned calibration disabled for V2; model changes reported separately." if forecast_mode == "v2" else "Hourly model; not necessarily the same horizon as day-ahead comparisons",

                    "evidence_method": evidence_method,
                    "pv_array_capacity_kwp": None,
                    "inverter_ac_limit_kw": None,
                    "panel_geometry": None,
                    "note": "Capacity, inverter and array geometry are not used by this historical hourly solar model; unavailable here, not inferred from entity names.",
                },
                "raw_expected_solar_kwh": energy(rows, "raw_solar_power_w"),
                "expected_solar_kwh": round(max(expected_solar, 0.0), 2),
                "adaptive_correction_percent": (0.0 if forecast_mode == "v2" else adaptive.get("applied_correction_percent", 0.0)),
                "adaptive_correction_applied": bool(adaptive.get("applied")) and forecast_mode != "v2",
                "expected_consumption_kwh": round(max(expected_load, 0.0), 2),
                "expected_grid_import_kwh": round(max(expected_import, 0.0), 2),
                "expected_grid_export_kwh": round(max(expected_export, 0.0), 2),
                "expected_solar_remaining_kwh": round(max(remaining_solar, 0.0), 2) if remaining_solar is not None else None,
                "expected_energy_balance_kwh": energy_balance,
                "battery_soc_end_percent": end_soc,
                "peak_hour": peak.get("hour") if peak else None,
                "peak_power_w": peak.get("solar_power_w") if peak else None,
                "condition": condition,
                "weather_forecast_applied": weather_applied,
                "evidence_method": evidence_method,
                "weather_match_diagnostics": {
                    "forecast_granularity": forecast_granularity,
                    "matched_rows": len([r for r in rows if r.get("weather_forecast_applied")]),
                    "expected_rows": len(rows),
                    "average_weather_factor": round(
                        sum(float(r.get("weather_factor") or 1.0) for r in rows if r.get("weather_forecast_applied"))
                        / max(1, len([r for r in rows if r.get("weather_forecast_applied")])),
                        3,
                    ) if weather_applied else None,
                    "sample": matched_weather_rows,
                },
            })

        # Public 24h/following-24h values are intentionally rolling horizons
        # from the current refresh time. The 7-day cards remain local calendar
        # days and therefore have a separate evidence contract.

        history_samples = sum(min(h["sample_count"], 21) for h in rolling_valid[:24])
        history_confidence = min(75, int(history_samples / max(24 * 21, 1) * 75)) if rolling_valid else 0
        forecast_weather_hours = sum(1 for row in rows_overlapping(now, rolling_48_end) if row.get("weather_forecast_applied"))
        weather_bonus = 20 if forecast_weather_hours >= 12 else (10 if forecast_weather_hours >= 4 else 0)
        live_bonus = 5 if flow_summary.get("status") == "Ready" else 0
        confidence = min(100, history_confidence + weather_bonus + live_bonus)
        confidence_label = "High" if confidence >= 80 else "Medium" if confidence >= 55 else "Low"
        base_method = "weather_adjusted_rolling_profile" if forecast_weather_hours >= 4 else "rolling_historical_profile"
        method = f"adaptive_{base_method}" if adaptive.get("applied") and forecast_mode != "v2" else base_method

        # v14.8.10.3 Forecast Intelligence: distinguish model coverage from
        # measured forward trust. Coverage says how much evidence the model has;
        # trust says how well matured forecasts have matched later measurements.
        accuracy_summary = {}
        if self.core is not None and hasattr(self.core, "prediction_accuracy"):
            try:
                accuracy_summary = self.core.prediction_accuracy.summary() or {}
            except Exception:  # noqa: BLE001 - forecast remains available
                accuracy_summary = {}
        forward_samples = int(max(0, self._number(accuracy_summary.get("sample_count"), 0)))
        trust_raw = accuracy_summary.get("trust_percent")
        measured_trust = None if trust_raw is None else max(0.0, min(100.0, self._number(trust_raw, 0.0)))
        trust_weight = min(0.45, forward_samples / 20.0 * 0.45)
        if measured_trust is None:
            forecast_quality_score = float(confidence)
        else:
            forecast_quality_score = confidence * (1.0 - trust_weight) + measured_trust * trust_weight
        forecast_quality_score = round(max(0.0, min(100.0, forecast_quality_score)), 1)
        forecast_quality_label = "High" if forecast_quality_score >= 80 else "Medium" if forecast_quality_score >= 55 else "Low"

        next24_rows = rows_overlapping(now, rolling_24_end)
        next48_rows = rows_overlapping(now, rolling_48_end)
        weather_coverage_24 = round(100.0 * sum(1 for r in next24_rows if r.get("weather_forecast_applied")) / max(1, len(next24_rows)), 1)
        weather_coverage_48 = round(100.0 * sum(1 for r in next48_rows if r.get("weather_forecast_applied")) / max(1, len(next48_rows)), 1)
        history_coverage_24 = round(100.0 * sum(1 for r in next24_rows if (r.get("sample_count") or 0) > 0) / max(1, len(next24_rows)), 1)

        # Range width is an evidence-aware planning band, not a probability
        # guarantee. Weak weather/history/trust evidence deliberately widens it.
        uncertainty_percent = 42.0 - forecast_quality_score * 0.28
        if measured_trust is None or forward_samples < 4:
            uncertainty_percent += 5.0
        if weather_coverage_24 < 50:
            uncertainty_percent += 4.0
        uncertainty_percent = round(max(12.0, min(45.0, uncertainty_percent)), 1)

        def range_for(value):
            value = max(0.0, float(value or 0.0))
            spread = uncertainty_percent / 100.0
            return {
                "low_kwh": round(max(0.0, value * (1.0 - spread)), 2),
                "expected_kwh": round(value, 2),
                "high_kwh": round(value * (1.0 + spread), 2),
                "uncertainty_percent": uncertainty_percent,
            }

        solar_range_next_24h = range_for(today_solar)
        solar_range_following_24h = range_for(tomorrow_solar)

        # Compact 2-hour curve for the Forecast UI. The full hourly payload stays
        # backend-only for Scheduler/Planning so Recorder attributes stay bounded.
        forecast_curve_24h = []
        curve_rows = rows_overlapping(now, rolling_24_end)
        for idx in range(0, len(curve_rows), 2):
            chunk = curve_rows[idx:idx + 2]
            if not chunk:
                continue
            start_time = row_local_time(chunk[0])
            if start_time is None:
                continue
            def avg_key(key):
                vals = [float(r.get(key) or 0.0) for r in chunk]
                return round(sum(vals) / max(1, len(vals)), 1)
            soc_values = [
                float(r.get("projected_battery_soc_percent"))
                for r in chunk if r.get("projected_battery_soc_percent") is not None
            ]
            forecast_curve_24h.append({
                "time": start_time.isoformat(),
                "solar_power_w": avg_key("solar_power_w"),
                "house_power_w": avg_key("house_power_w"),
                "surplus_power_w": avg_key("surplus_power_w"),
                "expected_battery_charge_power_w": avg_key("expected_battery_charge_power_w"),
                "flexible_surplus_power_w": avg_key("flexible_surplus_power_w"),
                "grid_import_power_w": avg_key("grid_import_power_w"),
                "grid_export_power_w": avg_key("grid_export_power_w"),
                "projected_battery_soc_percent": round(soc_values[-1], 1) if soc_values else None,
                "weather_coverage_percent": round(100.0 * sum(1 for r in chunk if r.get("weather_forecast_applied")) / len(chunk), 1),
            })

        # Rank non-overlapping two-hour surplus opportunities. These remain
        # recommendations only and never grant control authority.
        candidate_windows = []
        for idx in range(max(0, len(next24_rows) - 1)):
            pair = next24_rows[idx:idx + 2]
            if len(pair) < 2:
                continue
            start_time = row_local_time(pair[0])
            second_time = row_local_time(pair[1])
            if start_time is None or second_time is None:
                continue
            # A recommendation must cover two complete, consecutive future
            # physical hours, not a partly elapsed first hour or a DST gap.
            start_utc = dt_util.as_utc(start_time)
            second_utc = dt_util.as_utc(second_time)
            now_utc = dt_util.as_utc(now)
            if start_utc < now_utc or second_utc - start_utc != timedelta(hours=1):
                continue
            # A "verified solar-surplus" window needs hourly forecast
            # weather evidence for both hours; Legacy fallback is not
            # equivalent to verified weather coverage.
            if not all(r.get("weather_forecast_applied") for r in pair):
                continue
            avg_surplus = sum(float(r.get("flexible_surplus_power_w") or 0.0) for r in pair) / 2.0
            energy_kwh = sum(float(r.get("flexible_surplus_power_w") or 0.0) for r in pair) / 1000.0
            gross_avg_surplus = sum(float(r.get("surplus_power_w") or 0.0) for r in pair) / 2.0
            battery_avg = sum(float(r.get("expected_battery_charge_power_w") or 0.0) for r in pair) / 2.0
            if not positive_window(avg_surplus, energy_kwh):
                continue
            candidate_windows.append({
                "start": start_time.isoformat(),
                "end": dt_util.as_local(start_utc + timedelta(hours=2)).isoformat(),
                "label": f"{start_time:%H:%M}–{dt_util.as_local(start_utc + timedelta(hours=2)):%H:%M}",
                "expected_surplus_power_w": round(avg_surplus, 1),
                "expected_surplus_energy_kwh": round(energy_kwh, 2),
                "gross_solar_surplus_power_w": round(gross_avg_surplus, 1),
                "expected_battery_charge_power_w": round(battery_avg, 1),
                "hourly_weather_evidence_hours": 2,
                "window_duration_hours": 2,
                "recommendation_basis": "forecast_flexible_solar_surplus",
            })
        candidate_windows.sort(key=lambda x: x["expected_surplus_power_w"], reverse=True)
        surplus_windows = []
        occupied = []
        for window in candidate_windows:
            start_time = datetime.fromisoformat(window["start"])
            # Compare absolute instants, not local wall-clock datetimes:
            # the repeated 02:00 at the autumn DST transition has two
            # different UTC instants.
            start_instant = dt_util.as_utc(start_time)
            if any(abs((start_instant - used).total_seconds()) < 2 * 3600 for used in occupied):
                continue
            surplus_windows.append(window)
            occupied.append(start_instant)
            if len(surplus_windows) >= 3:
                break

        # Turn the existing hourly forecast into a compact energy plan.
        # This is recommendation-only evidence: it does not
        # schedule or control any device.
        next24_solar_surplus_kwh = energy_between(now, rolling_24_end, "surplus_power_w")
        next24_battery_charge_demand_kwh = energy_between(now, rolling_24_end, "expected_battery_charge_power_w")
        next24_flexible_surplus_kwh = energy_between(now, rolling_24_end, "flexible_surplus_power_w")
        peak_surplus_row = max(
            future_window_rows,
            key=lambda row: float(row.get("flexible_surplus_power_w") or 0.0),
            default=None,
        )

        if peak_surplus_row and not float(peak_surplus_row.get("flexible_surplus_power_w") or 0.0) > 0:
            peak_surplus_row = None

        soc_rows = [
            row for row in next24_rows
            if row.get("projected_battery_soc_percent") is not None
        ]
        soc_values = [float(row.get("projected_battery_soc_percent")) for row in soc_rows]
        soc_extrema = ([soc] + soc_values[:-1] + [soc_at(rolling_24_end)]) if soc_values else []
        battery_peak_row = max(
            soc_rows,
            key=lambda row: float(row.get("projected_battery_soc_percent") or 0.0),
            default=None,
        )

        def first_soc_time(threshold):
            for row in soc_rows:
                if float(row.get("projected_battery_soc_percent") or 0.0) >= threshold:
                    local = row_local_time(row)
                    return local.isoformat() if local is not None else row.get("time")
            return None

        battery_plan = {
            "available": bool(soc_rows),
            "start_soc_percent": round(soc, 1) if 0 <= soc <= 100 else None,
            "end_24h_soc_percent": soc_at(rolling_24_end),
            "minimum_24h_soc_percent": round(min(soc_extrema), 1) if soc_extrema else None,
            "maximum_24h_soc_percent": round(max(soc_extrema), 1) if soc_extrema else None,
            "peak_time": (
                row_local_time(battery_peak_row).isoformat()
                if battery_peak_row and row_local_time(battery_peak_row) is not None
                else None
            ),
            "reaches_80_at": first_soc_time(80.0),
            "reaches_90_at": first_soc_time(90.0),
            "reaches_100_at": first_soc_time(99.5),
            "reserve_percent": round(reserve_percent, 1),
            "capacity_kwh": round(battery_capacity_kwh, 2),
            "method": "hourly solar minus learned house demand with configured/default battery constraints",
        }

        # Fit flexible loads into the same hourly surplus forecast.  Registered
        # device metadata remains authoritative when available; Switch Hub
        # thresholds are also useful evidence even when a device has no rated
        # power metadata.
        flexible_types = {
            "ev_charger", "water_heater", "heat_pump", "dishwasher",
            "washing_machine", "dryer", "pool_pump", "smart_plug", "custom",
        }
        load_candidates = []
        registry_data = getattr(self.core.registry, "data", {}) if self.core is not None and getattr(self.core, "registry", None) is not None else {}
        for device in list(registry_data.get("devices", []) or []):
            if not isinstance(device, dict) or device.get("enabled", True) is False:
                continue
            dtype = str(device.get("type") or "custom").strip().lower()
            if dtype not in flexible_types:
                continue
            required = self._number(device.get("rated_power_w"), 0.0)
            runtime_minutes = max(15.0, self._number(device.get("runtime_minutes"), 60.0))
            if required <= 0:
                continue
            load_candidates.append({
                "id": str(device.get("id") or ""),
                "name": str(device.get("name") or device.get("id") or "Flexible load"),
                "required_power_w": round(required, 1),
                "runtime_minutes": round(runtime_minutes),
                "source": "registered_device",
            })

        existing_ids = {item["id"] for item in load_candidates}
        for hub in list(registry_data.get("switch_hub", []) or []):
            if not isinstance(hub, dict):
                continue
            hub_id = str(hub.get("id") or "")
            if hub_id in existing_ids:
                continue
            required = max(0.0, self._number(hub.get("solar_surplus_w"), 0.0))
            if required <= 0:
                continue
            load_candidates.append({
                "id": hub_id,
                "name": str(hub.get("name") or hub_id or "Switch Hub load"),
                "required_power_w": round(required, 1),
                "runtime_minutes": 60,
                "source": "switch_hub",
            })

        flexible_load_windows = []
        for load in load_candidates[:20]:
            required = float(load["required_power_w"])
            runtime_h = max(0.25, float(load["runtime_minutes"]) / 60.0)
            required_energy_kwh = required * runtime_h / 1000.0
            best_fit = None
            for window in candidate_windows:
                available_energy = float(window.get("expected_surplus_energy_kwh") or 0.0)
                avg_surplus = float(window.get("expected_surplus_power_w") or 0.0)
                coverage = min(
                    avg_surplus / max(required, 1.0),
                    available_energy / max(required_energy_kwh, 0.001),
                )
                fit_score = max(0.0, min(1.5, coverage))
                if best_fit is None or fit_score > best_fit["fit_score"]:
                    best_fit = {
                        **window,
                        "fit_score": fit_score,
                        "required_energy_kwh": required_energy_kwh,
                    }
            if best_fit is None:
                best_fit = {"fit_score": 0.0, "required_energy_kwh": required_energy_kwh,
                            "expected_surplus_power_w": 0, "expected_surplus_energy_kwh": 0}
            fit_percent = round(min(100.0, best_fit["fit_score"] * 100.0))
            status = "Good fit" if fit_percent >= 90 else "Partial fit" if fit_percent >= 50 else "Wait"
            flexible_load_windows.append({
                **load,
                "window": best_fit.get("label"),
                "window_start": best_fit.get("start"),
                "window_end": best_fit.get("end"),
                "expected_surplus_power_w": best_fit.get("expected_surplus_power_w"),
                "expected_surplus_energy_kwh": best_fit.get("expected_surplus_energy_kwh"),
                "required_energy_kwh": round(best_fit["required_energy_kwh"], 2),
                "fit_percent": fit_percent,
                "status": status,
            })
        flexible_load_windows.sort(
            key=lambda row: (row.get("fit_percent", 0), row.get("expected_surplus_power_w", 0)),
            reverse=True,
        )

        energy_plan = {
            "status": "Ready" if future_window_rows else "Collecting",
            "expected_surplus_next_24h_kwh": round(next24_solar_surplus_kwh, 2),
            "solar_surplus_next_24h_kwh": round(next24_solar_surplus_kwh, 2),
            "battery_charging_demand_next_24h_kwh": round(next24_battery_charge_demand_kwh, 2),
            "flexible_surplus_next_24h_kwh": round(next24_flexible_surplus_kwh, 2),
            "peak_surplus_power_w": round(float((peak_surplus_row or {}).get("flexible_surplus_power_w") or 0.0), 1),
            "peak_flexible_surplus_power_w": round(float((peak_surplus_row or {}).get("flexible_surplus_power_w") or 0.0), 1),
            "peak_surplus_time": (
                row_local_time(peak_surplus_row).isoformat()
                if peak_surplus_row and row_local_time(peak_surplus_row) is not None
                else None
            ),
            "best_surplus_window": dict(surplus_windows[0]) if surplus_windows else None,
            "battery": battery_plan,
            "flexible_load_windows": flexible_load_windows[:8],
            "recommendation_only": True,
            "method": "Hourly calibrated solar forecast minus learned house demand, then expected battery charging; flexible-load windows use only the remaining surplus.",
        }

        risk_flags = []
        if weather_coverage_24 < 25:
            risk_flags.append({"id": "weather", "severity": "warning", "text": "Limited timestamped weather coverage in the next 24 hours."})
        elif weather_coverage_24 < 75:
            risk_flags.append({"id": "weather", "severity": "info", "text": "Weather coverage is partial; historical profiles fill uncovered hours."})
        if history_coverage_24 < 75:
            risk_flags.append({"id": "history", "severity": "warning", "text": "Some forecast hours still have limited local historical samples."})
        if measured_trust is None or forward_samples < 4:
            risk_flags.append({"id": "trust", "severity": "info", "text": "Forward-matched trust is still collecting matured forecast observations."})

        forecast_quality = {
            "score": forecast_quality_score,
            "label": forecast_quality_label,
            "model_confidence_percent": round(float(confidence), 1),
            "measured_forward_trust_percent": round(measured_trust, 1) if measured_trust is not None else None,
            "forward_match_count": forward_samples,
            "weather_coverage_next_24h_percent": weather_coverage_24,
            "weather_coverage_next_48h_percent": weather_coverage_48,
            "history_coverage_next_24h_percent": history_coverage_24,
            "uncertainty_band_percent": uncertainty_percent,
            "range_contract": "Evidence-aware planning range; not a statistical probability guarantee.",
        }

        # Enrich calendar-day cards with per-day evidence and a bounded solar
        # range while retaining every v14.8.10.2 key unchanged.
        for day in daily_forecast:
            diagnostics = day.get("weather_match_diagnostics") if isinstance(day.get("weather_match_diagnostics"), dict) else {}
            matched = int(diagnostics.get("matched_rows") or 0)
            # A local calendar day may contain 23, 24, or 25 physical
            # hours. Coverage must use the day's actual row count.
            day_hours = int(diagnostics.get("expected_rows") or 0)
            day_weather_coverage = round(min(100.0, matched / day_hours * 100.0), 1) if day_hours else 0.0
            day_quality = max(20.0, min(100.0, forecast_quality_score - max(0.0, 60.0 - day_weather_coverage) * 0.18))
            # Missing/partial weather must not be described as high-confidence.
            # This changes only quality metadata, never forecast energy values.
            if day_weather_coverage == 0:
                day_quality = min(day_quality, 35.0)
                day["weather_evidence_status"] = "missing_hourly_weather_fallback"
            elif day_weather_coverage < 80:
                day_quality = min(day_quality, 54.0)
                day["weather_evidence_status"] = "partial_hourly_weather"
            else:
                day["weather_evidence_status"] = "hourly_weather_available"
            day_spread = max(12.0, min(48.0, uncertainty_percent + max(0.0, 60.0 - day_weather_coverage) * 0.10))
            expected_day_solar = max(0.0, float(day.get("expected_solar_kwh") or 0.0))
            day["quality_percent"] = round(day_quality, 1)
            day["quality_label"] = "High" if day_quality >= 80 else "Medium" if day_quality >= 55 else "Low"
            day["weather_coverage_percent"] = day_weather_coverage
            day["solar_range_low_kwh"] = round(max(0.0, expected_day_solar * (1.0 - day_spread / 100.0)), 2)
            day["solar_range_high_kwh"] = round(expected_day_solar * (1.0 + day_spread / 100.0), 2)

        best_window = None
        # Only complete, weather-supported two-hour candidates are eligible
        # for a "best surplus window". A generic single-hour peak is not a
        # verified two-hour recommendation.
        if surplus_windows:
            best_window = dict(surplus_windows[0])
        recommendations = []
        if best_window and (best_window.get("expected_surplus_power_w") or 0) >= 500:
            recommendations.append({"action": "Use flexible loads", "window": best_window["label"], "reason": "The strongest predicted solar surplus is available in this window.", "confidence": confidence})
        if tomorrow_import > 2:
            recommendations.append({"action": "Preserve battery reserve", "window": "Before evening peak", "reason": f"Tomorrow's model predicts about {tomorrow_import:.1f} kWh of grid import.", "confidence": confidence})
        if not recommendations:
            recommendations.append({"action": "No schedule change", "window": "Current plan", "reason": "No strong forecast-driven opportunity is detected yet.", "confidence": confidence})

        rolling_timeline_rows = rows_overlapping(now, rolling_24_end)
        timeline = [{k: row.get(k) for k in ("time", "raw_solar_power_w", "solar_power_w", "adaptive_correction_percent", "calibration_context", "calibration_source", "house_power_w", "surplus_power_w", "expected_battery_charge_power_w", "flexible_surplus_power_w", "grid_import_power_w", "grid_export_power_w", "projected_battery_soc_percent", "condition")} for row in rolling_timeline_rows]

        context_counts: dict[str, int] = {}
        context_corrected_hours = 0
        for row in rolling_timeline_rows:
            context = str(row.get("calibration_context") or "Other")
            context_counts[context] = context_counts.get(context, 0) + 1
            if row.get("calibration_source") == "weather_context":
                context_corrected_hours += 1
        contextual_calibration = {
            "status": "Disabled for V2" if forecast_mode == "v2" else "Active" if context_corrected_hours else "Collecting" if not adaptive.get("contextual_learning_ready") else "Ready · no matching weather hours",
            "active_next_24h_hours": context_corrected_hours,
            "next_24h_context_hours": context_counts,
            "patterns": contextual_patterns,
            "fallback": "disabled for V2" if forecast_mode == "v2" else "global adaptive correction",
            "method": "Weather-group calibration uses completed pre-day forecast-vs-actual evidence only.",
            "guardrail_percent": 12.5,
        }

        # Read-only pricing inputs from the existing V2 calculation. Keep this
        # off the public forecast sensor and outside the forecasting algorithm.
        self.finance_hours = tuple(
            (row["time"], row["solar_power_w"], row["house_power_w"],
             row["grid_import_power_w"], row["grid_export_power_w"])
            for row in hourly
        )
        self.last = {
            "status": "Ready" if production_history_ready else "Waiting",
            "forecast_engine_mode": forecast_mode,
            "method": method,
            "confidence": confidence,
            "confidence_label": confidence_label,
            "confidence_factors": {"history": history_confidence, "weather": weather_bonus, "live_context": live_bonus},
            "forecast_quality": forecast_quality,
            "solar_range_next_24h": solar_range_next_24h,
            "solar_range_following_24h": solar_range_following_24h,
            "forecast_curve_24h": forecast_curve_24h,
            "surplus_windows": surplus_windows,
            "energy_plan": energy_plan,
            "risk_flags": risk_flags,
            "calendar_aligned": True,
            "weather_forecast_hours_48h": forecast_weather_hours,
            "weather_fallback": "historical_profile" if forecast_weather_hours < 4 else None,
            "weather": {
                **{k: weather.get(k) for k in ("entity_id", "condition", "temperature", "cloud_coverage", "forecast_available", "forecast_granularity", "solar_factor")},
                "forecast_diagnostics": weather.get("forecast_diagnostics"),
            },
            "raw_expected_solar_next_24h_kwh": raw_today_solar,
            "raw_expected_solar_following_24h_kwh": raw_tomorrow_solar,
            "expected_solar_next_24h_kwh": today_solar,
            "expected_solar_following_24h_kwh": tomorrow_solar,
            "adaptive_correction": ({**adaptive, "applied": False, "applied_correction_percent": 0.0, "correction_factor": 1.0, "automatic_correction_applied": False, "status": "Disabled for V2", "reason": "Historical learning recommendations are retained but not applied to V2 pending authoritative forward validation."} if forecast_mode == "v2" else adaptive),
            "contextual_calibration": contextual_calibration,
            "expected_consumption_next_24h_kwh": today_load,
            "expected_consumption_following_24h_kwh": tomorrow_load,
            "expected_grid_import_next_24h_kwh": today_import,
            "expected_grid_import_following_24h_kwh": tomorrow_import,
            "expected_grid_export_next_24h_kwh": today_export,
            "expected_grid_export_following_24h_kwh": tomorrow_export,
            "projected_battery_soc_24h_percent": soc_at(rolling_24_end),
            "projected_battery_soc_48h_percent": soc_at(rolling_48_end),
            "rolling_horizon": True,
            "rolling_horizon_started_at": now.isoformat(),
            "daily_forecast": daily_forecast,
            "forecast_horizon_hours": len(hourly),
            # Backend planning evidence handoff. These are the exact hourly rows
            # already calculated above; no second forecast is created. Keep 72
            # hours so Scheduler can build a true rolling 48-hour horizon even
            # late in the current day. The public Forecast sensor intentionally
            # does not expose this large internal planning payload.
            "planning_hourly": hourly[:72],
            "timeline_24h": timeline,
            "best_surplus_window": best_window,
            "recommendations": recommendations[:3],
            "summary": (
                f"Next 24 hours: {today_solar:.1f} kWh solar, {today_load:.1f} kWh consumption, "
                f"{next24_flexible_surplus_kwh:.1f} kWh flexible surplus after expected battery charging, {today_import:.1f} kWh import and "
                f"{today_export:.1f} kWh export."
                if production_history_ready else "More historical samples are needed for a forecast."
            ),
            "limitations": "Rolling 24-hour headline forecast with calendar-aligned 7-day local statistical outlook. Future weather adjustment is applied only when timestamped Home Assistant forecast rows are available; otherwise Zeus preserves the learned historical solar profile and lowers confidence. Mature completed pre-day comparisons can apply a bounded global correction (±15%) or, when enough matching evidence exists, a stricter Sunny/Cloudy contextual correction (±12.5%). Raw forecast values remain exposed for audit. Battery projection uses conservative generic efficiency and capacity assumptions until battery metadata is available.",
            "safety": "Forecast and recommendations only. No device control.",
            "recorder_safe": True,
        }
        return self.last

    def summary(self) -> dict[str, Any]:
        return self.last


class OptimizerEngine:
    """Generate transparent, recommendation-only energy and cost advice."""

    FLEXIBLE_TYPES = {"ev_charger", "water_heater", "heat_pump", "dishwasher", "washing_machine", "dryer", "pool_pump", "smart_plug"}

    def __init__(self, hass, event_bus, registry, energy_flow, forecast) -> None:
        self.hass = hass
        self.event_bus = event_bus
        self.registry = registry
        self.energy_flow = energy_flow
        self.forecast = forecast
        self.last = {"status": "Waiting", "recommendations": [], "timeline": []}

    @staticmethod
    def _number(value, default=0.0):
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    def refresh(self) -> dict[str, Any]:
        flow = self.energy_flow.summary()
        flows = flow.get("flows", {})
        def fw(key): return self._number((flows.get(key) or {}).get("w"), 0.0)
        solar_w, house_w = fw("solar_power"), fw("house_power")
        export_w, import_w = fw("grid_export_power"), fw("grid_import_power")
        charge_w, discharge_w = fw("battery_charge_power"), fw("battery_discharge_power")
        soc = flows.get("battery_soc_percent")
        available_surplus_w = max(export_w, solar_w - house_w - charge_w, 0.0)
        tariff = self.registry.data.get("sources", {}).get("tariffs", {}) or {}
        import_tariff, export_tariff = fixed_projection_rates(tariff)
        currency = str(tariff.get("currency") or "CHF")
        devices = [d for d in self.registry.data.get("devices", []) if d.get("enabled", True)]
        candidates = [d for d in devices if SchedulerEngine._is_flexible_load(d)[0]]
        recommendations=[]
        for device in sorted(candidates, key=lambda d: self._number(d.get("priority"), 50), reverse=True):
            power_entity=device.get("power_entity")
            current=0.0
            if power_entity and (st:=self.hass.states.get(power_entity)) is not None:
                current=self._number(st.state,0.0)
                if str(st.attributes.get("unit_of_measurement") or "").lower()=="kw": current*=1000
            required=max(self._number(device.get("rated_power_w"),0.0), current, 500.0)
            runtime=max(self._number(device.get("runtime_minutes"),60.0),15.0)
            energy=required*runtime/60000.0
            covered = min(energy, max(0.0, export_w) * runtime / 60000)
            saving = covered * (import_tariff - export_tariff) if None not in (import_tariff, export_tariff) else None
            idle = current <= max(10.0, required * 0.08)
            if idle and available_surplus_w >= required * 0.75:
                action="Run now"; reason=f"Solar surplus ({available_surplus_w:.0f} W) can cover most of this device's expected demand."; confidence=min(97,72+int(available_surplus_w/max(required,1)*12))
            elif idle and export_w >= max(250.0, required * 0.30):
                action="Consider now"; reason=f"The home is exporting {export_w:.0f} W; using this device now could increase self-consumption."; confidence=74
            elif idle and import_w>750:
                action="Delay"; reason=f"Grid import is elevated at {import_w:.0f} W and no useful solar surplus is available."; confidence=82
            elif not idle:
                action="Hold"; reason="The device is already running, so no start recommendation is needed."; confidence=88
            else:
                action="Hold"; reason="No strong live optimization opportunity is present."; confidence=58
            device_name = device.get("name") or device.get("id") or "Unnamed device"
            action_title = {
                "Run now": f"Run {device_name} now",
                "Consider now": f"Consider running {device_name} now",
                "Delay": f"Delay {device_name}",
                "Hold": f"Hold {device_name}",
            }.get(action, f"{action} — {device_name}")
            recommendations.append({
                "title": action_title,
                "target": device_name,
                "device_id": device.get("id"),
                "device_name": device_name,
                "device_type": device.get("type") or "custom",
                "device_icon": device.get("icon"),
                "room_id": device.get("room_id") or device.get("room"),
                "action": action,
                "reason": reason,
                "confidence": confidence,
                "current_power_w": round(current, 1),
                "current_state": "Running" if current > 10 else "Idle",
                "required_power_w": round(required, 1),
                "recommended_duration_minutes": round(runtime),
                "expected_energy_kwh": round(energy, 3),
                "estimated_saving": round(saving, 2) if saving is not None else None,
                "currency": currency,
            })
        if not recommendations:
            recommendations=[{"title":"Register a flexible device","action":"Hold","target":"Home","device_name":"Home","reason":"Register a flexible device to receive device-specific recommendations.","confidence":55,"estimated_saving":0,"currency":currency}]
        hourly=(self.forecast.summary().get("planning_hourly") or self.forecast.summary().get("hourly") or [])[:24]
        timeline=[]
        for row in hourly:
            surplus=self._number(row.get("surplus_power_w"),0.0)
            timeline.append({"time":row.get("time"),"solar_power_w":round(self._number(row.get("solar_power_w"),0.0),1),"surplus_power_w":round(surplus,1),"quality":"best" if surplus>=2000 else "good" if surplus>=500 else "low"})
        self.last={"status":"Ready","mode":"recommendation_only","recommendation_count":len(recommendations),"recommendations":recommendations[:8],"best_action":recommendations[0],"inputs":{"solar_power_w":round(solar_w,1),"house_power_w":round(house_w,1),"grid_import_w":round(import_w,1),"grid_export_w":round(export_w,1),"battery_charge_w":round(charge_w,1),"battery_discharge_w":round(discharge_w,1),"battery_soc_percent":soc,"available_surplus_w":round(available_surplus_w,1),"import_tariff":import_tariff,"export_tariff":export_tariff,"currency":currency,"forecast_confidence":self.forecast.summary().get("confidence_percent") or self.forecast.summary().get("confidence")},"timeline":timeline,"flexible_device_count":len(candidates),"summary":recommendations[0]["reason"],"safety":"Recommendation only. Zeus does not control devices."}
        return self.last

    def summary(self) -> dict[str, Any]:
        return self.last


class SchedulerEngine:
    """Create evidence-aware, recommendation-only flexible-load plans.

    Flexible Load Planning extends the existing canonical Scheduler rather than
    creating a parallel planning/accounting engine. Forecast slots, registered
    devices and configured tariffs remain authoritative. Type-default power or
    runtime profiles may rank a planning suggestion, but are explicitly marked
    as assumptions and are withheld from quantified kWh/CHF opportunity totals.
    Zeus never calls Home Assistant services or changes device state.
    """

    VERSION = "10.20"
    DEFAULT_PROFILES = {
        "dishwasher": (1200.0, 120), "washing_machine": (700.0, 90),
        "dryer": (2200.0, 100), "ev_charger": (3700.0, 180),
        "water_heater": (2000.0, 90), "heat_pump": (1800.0, 120),
        "pool_pump": (900.0, 180), "air_conditioner": (1200.0, 120),
        "smart_plug": (800.0, 60), "custom": (1000.0, 60),
    }
    PRIORITY_WEIGHT = {"high": 30.0, "medium": 15.0, "low": 0.0}
    AUTO_FLEXIBLE_TYPES = {
        "ev_charger", "water_heater", "heat_pump", "dishwasher",
        "washing_machine", "dryer", "pool_pump", "air_conditioner",
    }
    ROLE_LABELS = {
        "ev_charger": "EV / Car", "water_heater": "DHW", "heat_pump": "Heat Pump",
        "dishwasher": "Dishwasher", "washing_machine": "Washing Machine", "dryer": "Dryer",
        "pool_pump": "Pool Pump", "air_conditioner": "Air Conditioner", "smart_plug": "Smart Plug",
        "custom": "Custom Load",
    }
    TYPE_ALIASES = {
        "ev": "ev_charger", "ev charger": "ev_charger", "ev_charger": "ev_charger",
        "wallbox": "ev_charger", "car": "ev_charger", "vehicle": "ev_charger",
        "dhw": "water_heater", "water heater": "water_heater", "water_heater": "water_heater",
        "hot water": "water_heater", "hot_water": "water_heater", "boiler": "water_heater",
        "heat pump": "heat_pump", "heat_pump": "heat_pump", "heatpump": "heat_pump",
        "dishwasher": "dishwasher", "washing machine": "washing_machine", "washing_machine": "washing_machine",
        "washer": "washing_machine", "dryer": "dryer", "tumble dryer": "dryer",
        "pool pump": "pool_pump", "pool_pump": "pool_pump",
        "air conditioner": "air_conditioner", "air_conditioner": "air_conditioner", "ac": "air_conditioner",
        "smart plug": "smart_plug", "smart_plug": "smart_plug",
        "custom": "custom", "other": "custom", "generic load": "custom",
    }

    def __init__(self, event_bus, registry, forecast, optimizer, device_analytics=None) -> None:
        self.event_bus = event_bus
        self.registry = registry
        self.forecast = forecast
        self.optimizer = optimizer
        self.device_analytics = device_analytics
        self.last = {"status": "Waiting", "plan": [], "schedule": []}

    @staticmethod
    def _number(value: Any, default: float = 0.0) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    @classmethod
    def _canonical_device_type(cls, device: dict[str, Any]) -> str:
        raw = str(device.get("type") or device.get("device_type") or "").strip().lower()
        normalized = re.sub(r"[_\-]+", " ", raw)
        normalized = re.sub(r"\s+", " ", normalized).strip()
        return cls.TYPE_ALIASES.get(raw, cls.TYPE_ALIASES.get(normalized, raw.replace(" ", "_") or "custom"))

    @classmethod
    def _is_flexible_load(cls, device: dict[str, Any]) -> tuple[bool, str, str]:
        dtype = cls._canonical_device_type(device)
        if not is_consuming_load(device):
            return False, dtype, "excluded_non_consuming_source_or_meter"
        if device.get("flexible") is False:
            return False, dtype, "explicit_flexible_false"
        if device.get("flexible") is True:
            return True, dtype, "explicit_flexible_true"
        category = str(device.get("category") or "").strip().lower().replace("-", "_").replace(" ", "_")
        groups = {str(x).strip().lower().replace("-", "_").replace(" ", "_") for x in (device.get("group_ids") or [])}
        if category in {"flexible", "flexible_load"}:
            return True, dtype, "explicit_flexible_load_category"
        if "flexible_loads" in groups or "flexible_load" in groups:
            return True, dtype, "explicit_flexible_load_group"
        if dtype in cls.AUTO_FLEXIBLE_TYPES:
            return True, dtype, "canonical_auto_flexible_type"
        if dtype in {"custom", "smart_plug"}:
            return False, dtype, "generic_load_requires_explicit_flexible_evidence"
        return False, dtype, "not_marked_flexible"

    @staticmethod
    def _dt(value: Any) -> datetime | None:
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            return None

    def _historical_profile(self, device: dict[str, Any]) -> dict[str, Any] | None:
        if self.device_analytics is None:
            return None
        summary = self.device_analytics.summary() or {}
        device_id = str(device.get("id") or "")
        for row in summary.get("devices") or []:
            if str(row.get("id") or "") != device_id:
                continue
            profile = row.get("historical_planning_profile")
            if not isinstance(profile, dict):
                return None
            result = dict(profile)
            sources = row.get("planning_evidence_sources")
            if isinstance(sources, dict):
                result["source_diagnostics"] = dict(sources)
            return result
        return None

    def _profile(self, device: dict[str, Any]) -> dict[str, Any]:
        """Resolve a planning profile from canonical registered device evidence.

        Qualification is deliberately strict: type defaults may rank a load but
        never create quantified kWh/CHF. A load becomes quantification-supported
        only from a registered energy requirement, or from registered power plus
        registered runtime/duration evidence.
        """
        dtype = self._canonical_device_type(device)
        default_power, default_minutes = self.DEFAULT_PROFILES.get(dtype, self.DEFAULT_PROFILES["custom"])

        def first_value(keys):
            for key in keys:
                value = device.get(key)
                if value is not None and value != "":
                    return value, key
            return None, None

        power_value, power_key = first_value((
            "expected_power_w", "rated_power_w", "nominal_power_w", "power_w",
            "device_power_w", "max_power_w",
        ))
        runtime_value, runtime_key = first_value((
            "runtime_minutes", "expected_runtime_minutes", "duration_minutes",
            "cycle_minutes", "planned_runtime_minutes",
        ))
        energy_value, energy_key = first_value((
            "expected_energy_kwh", "energy_requirement_kwh", "required_energy_kwh",
            "target_energy_kwh", "cycle_energy_kwh",
        ))

        explicit_power = power_key is not None
        explicit_runtime = runtime_key is not None
        explicit_energy = energy_key is not None

        power = max(50.0, self._number(power_value, default_power))
        minutes = int(max(15, min(24 * 60, self._number(runtime_value, default_minutes))))
        energy = max(0.01, self._number(energy_value, power * minutes / 60000.0))

        registered_fields = []
        if explicit_energy:
            registered_fields.append(energy_key)
        if explicit_power:
            registered_fields.append(power_key)
        if explicit_runtime:
            registered_fields.append(runtime_key)

        historical = self._historical_profile(device)
        historical_supported = bool(historical and historical.get("quantification_supported") is True)

        if explicit_energy:
            source = "registered_energy_requirement"
            supported = True
            evidence_confidence = 100
        elif explicit_power and explicit_runtime:
            source = "registered_power_and_runtime"
            supported = True
            evidence_confidence = 100
        elif historical_supported:
            source = "device_analytics_historical_profile"
            supported = True
            evidence_confidence = int(self._number(historical.get("confidence_percent"), 70))
            power = max(50.0, self._number(historical.get("typical_power_w"), power))
            minutes = int(max(15, min(24 * 60, self._number(historical.get("typical_runtime_minutes"), minutes))))
            energy = max(0.01, self._number(historical.get("typical_energy_kwh"), power * minutes / 60000.0))
        elif explicit_power or explicit_runtime:
            source = "partial_registered_profile_with_type_default"
            supported = False
            evidence_confidence = None
        else:
            source = "type_default_profile"
            supported = False
            evidence_confidence = None

        missing = []
        if not supported:
            if not explicit_energy and not explicit_power:
                missing.append("registered power or registered energy requirement")
            if not explicit_energy and not explicit_runtime:
                missing.append("registered runtime/duration or registered energy requirement")
            if historical:
                missing.extend(str(x) for x in (historical.get("missing_evidence") or []) if x)

        if supported:
            assumption = (
                None if source.startswith("registered_") else
                "Quantification uses a canonical Device Analytics historical typical active-day profile; it is an evidence-based estimate, not a registered fixed cycle."
            )
        else:
            missing_text = "; ".join(dict.fromkeys(missing)) if missing else "complete registered or historical profile evidence"
            assumption = (
                f"Uses the Scheduler default {dtype} planning profile "
                f"({default_power:.0f} W, {default_minutes} min) for ranking only. "
                f"Missing evidence: {missing_text}."
            )

        return {
            "power_w": power,
            "runtime_minutes": minutes,
            "energy_kwh": energy,
            "profile_source": source,
            "registered_fields": registered_fields,
            "historical_evidence": historical,
            "evidence_confidence_percent": evidence_confidence,
            "missing_evidence": list(dict.fromkeys(missing)),
            "qualification_rule": "registered_energy_requirement OR registered_power_plus_runtime OR qualified_device_analytics_historical_profile",
            "quantification_supported": supported,
            "assumption": assumption,
        }

    def _device_need_evidence(self, device: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
        """Distinguish schedulable capability from evidence of a current need.

        Historical behavior can qualify a typical cycle profile, but it does not
        prove that today's appliance cycle is needed. Available solar never creates
        a device need by itself.
        """
        truthy_flags = []
        for key in (
            "needs_run", "run_required", "cycle_required", "schedule_required",
            "pending_cycle", "needs_charge", "charge_required",
        ):
            if device.get(key) is True:
                truthy_flags.append(key)

        deadline = device.get("deadline") or device.get("schedule_deadline") or device.get("latest_end")
        earliest = device.get("earliest_start") or device.get("schedule_earliest")

        historical = profile.get("historical_evidence") if isinstance(profile.get("historical_evidence"), dict) else {}
        active_days = int(self._number(historical.get("active_days"), 0))
        maturity = self._number(historical.get("maturity_percent"), min(100.0, active_days * 5.0))
        pattern_known = bool(profile.get("profile_source") == "device_analytics_historical_profile" and active_days >= 5)

        explicit_need = bool(truthy_flags or deadline)
        if explicit_need:
            status = "required"
            reason = "Explicit registered need/deadline evidence says this flexible load currently requires scheduling."
            confidence = 100
        elif pattern_known:
            status = "pattern_known_no_current_need"
            reason = "Zeus has a qualified historical cycle profile, but no evidence says a cycle is currently needed."
            confidence = int(max(40.0, min(90.0, maturity)))
        else:
            status = "need_unknown"
            reason = "This load can be planned, but no current need-to-run evidence is available."
            confidence = None

        return {
            "status": status,
            "should_schedule_now": explicit_need,
            "explicit_need": explicit_need,
            "explicit_need_flags": truthy_flags,
            "earliest_start": earliest,
            "deadline": deadline,
            "historical_pattern_known": pattern_known,
            "historical_active_days": active_days,
            "historical_maturity_percent": round(maturity, 1),
            "confidence_percent": confidence,
            "reason": reason,
            "policy": "Available solar and historical cadence alone never prove that a device needs to run.",
        }

    def _evidence_rank(self, item: dict[str, Any], forecast_confidence: Any) -> dict[str, Any]:
        """Return a transparent evidence-aware recommendation score.

        This score re-orders advisory recommendations only. It does not change
        forecast allocation, device state, energy accounting, or profile
        qualification. If no extra evidence exists, the original Scheduler
        score remains the effective fallback.
        """
        base = self._number(item.get("score"))
        evidence = item.get("profile_evidence") if isinstance(item.get("profile_evidence"), dict) else {}
        historical = evidence.get("historical_profile") if isinstance(evidence.get("historical_profile"), dict) else {}

        supported = bool(item.get("quantification_supported"))
        active_days = max(0.0, self._number(historical.get("active_days")))
        maturity = historical.get("maturity_percent")
        if maturity is None:
            maturity = min(100.0, active_days / 5.0 * 100.0)
        maturity = max(0.0, min(100.0, self._number(maturity)))

        # Qualified/registered evidence gets the strongest confidence bonus.
        # Learning history earns only a bounded maturity bonus and can never
        # masquerade as a fully qualified profile.
        qualification_bonus = 18.0 if supported else 0.0
        maturity_bonus = 0.0 if supported else maturity * 0.12

        fc = max(0.0, min(100.0, self._number(forecast_confidence)))
        forecast_bonus = fc * 0.08 if fc > 0 else 0.0

        # Registered timing constraints are evidence that a window is relevant,
        # not proof the load needs to run.
        constraint_bonus = 3.0 if item.get("constraints_applied") else 0.0

        # Tariff value is used only when the profile is already quantified.
        saving = item.get("estimated_saving")
        tariff_bonus = 0.0
        if supported and saving is not None:
            tariff_bonus = min(8.0, max(0.0, self._number(saving)) * 8.0)

        total = base + qualification_bonus + maturity_bonus + forecast_bonus + constraint_bonus + tariff_bonus
        return {
            "score": round(total, 1),
            "base_scheduler_score": round(base, 1),
            "qualification_bonus": round(qualification_bonus, 1),
            "maturity_bonus": round(maturity_bonus, 1),
            "forecast_bonus": round(forecast_bonus, 1),
            "constraint_bonus": round(constraint_bonus, 1),
            "tariff_bonus": round(tariff_bonus, 1),
            "historical_maturity_percent": round(maturity, 1),
            "profile_supported": supported,
            "policy": "Advisory re-ranking only; original Scheduler score remains fallback. No EV SOC/need or appliance availability is inferred.",
        }

    def _allowed(self, device: dict[str, Any], start: datetime, end: datetime) -> bool:
        earliest = self._dt(device.get("earliest_start") or device.get("schedule_earliest"))
        deadline = self._dt(device.get("deadline") or device.get("schedule_deadline") or device.get("latest_end"))
        if earliest and start < earliest:
            return False
        if deadline and end > deadline:
            return False
        allowed_hours = device.get("allowed_start_hours")
        if isinstance(allowed_hours, list) and allowed_hours:
            try:
                if start.hour not in {int(x) for x in allowed_hours}:
                    return False
            except (TypeError, ValueError):
                pass
        quiet = device.get("quiet_hours")
        if isinstance(quiet, dict):
            q_start, q_end = quiet.get("start"), quiet.get("end")
            try:
                q_start, q_end = int(q_start), int(q_end)
                in_quiet = q_start <= start.hour < q_end if q_start < q_end else start.hour >= q_start or start.hour < q_end
                if in_quiet:
                    return False
            except (TypeError, ValueError):
                pass
        return True

    def refresh(self) -> dict[str, Any]:
        forecast = self.forecast.summary()
        optimizer = self.optimizer.summary()
        tariffs = self.registry.data.get("sources", {}).get("tariffs", {})
        import_rate, export_rate = fixed_projection_rates(tariffs)
        currency = str(tariffs.get("currency") or "CHF").upper()[:4]
        tariff_enabled = None not in (import_rate, export_rate)
        now = datetime.now(timezone.utc)

        # Build a rolling 48-hour planning horizon from *now*, not from the
        # forecast array's midnight origin. Forecast publishes 168 canonical
        # hourly rows, so slicing the first 48 before removing elapsed hours
        # could leave too little (or no) tomorrow horizon late in the day.
        raw_slots = []
        forecast_slots = forecast.get("planning_hourly") or forecast.get("hourly") or []
        for row in forecast_slots:
            start = self._dt(row.get("time"))
            if not start or start < now - timedelta(hours=1):
                continue
            raw_slots.append({
                "start": start, "solar_w": max(0.0, self._number(row.get("solar_power_w"))),
                "house_w": max(0.0, self._number(row.get("house_power_w"))),
                "surplus_w": max(0.0, self._number(row.get("surplus_power_w"))),
                "condition": row.get("condition"), "sample_count": int(self._number(row.get("sample_count"))),
            })
            if len(raw_slots) >= 48:
                break

        # Runtime diagnostics belong to Scheduler and are created immediately
        # after the canonical rolling Forecast horizon is assembled.
        slot_diagnostics = {
            "forecast_planning_row_count": len(forecast_slots),
            "rolling_slot_count": len(raw_slots),
            "surplus_slot_count": sum(1 for x in raw_slots if x.get("surplus_w", 0) > 0),
            "strong_surplus_slot_count": sum(1 for x in raw_slots if x.get("surplus_w", 0) >= 500),
            "max_surplus_w": round(max((self._number(x.get("surplus_w")) for x in raw_slots), default=0.0), 1),
            "first_slot": raw_slots[0]["start"].isoformat() if raw_slots else None,
            "last_slot": raw_slots[-1]["start"].isoformat() if raw_slots else None,
            "source": "Canonical Forecast planning_hourly",
        }

        devices = [d for d in self.registry.data.get("devices", []) if d.get("enabled", True)]
        classification_diagnostics: list[dict[str, Any]] = []
        flexible = []
        for source_device in devices:
            allowed, dtype, reason = self._is_flexible_load(source_device)
            classification_diagnostics.append({
                "device_id": source_device.get("id"),
                "device_name": source_device.get("name") or source_device.get("id"),
                "stored_type": source_device.get("type") or source_device.get("device_type"),
                "canonical_type": dtype,
                "category": source_device.get("category"),
                "group_ids": list(source_device.get("group_ids") or []),
                "flexible_flag": source_device.get("flexible"),
                "included": allowed,
                "reason": reason,
            })
            if allowed:
                device = dict(source_device)
                device["type"] = dtype
                flexible.append(device)
        flexible.sort(key=lambda d: self.PRIORITY_WEIGHT.get(str(d.get("priority") or "medium").lower(), 15.0), reverse=True)

        need_diagnostics: list[dict[str, Any]] = []
        schedulable_flexible: list[dict[str, Any]] = []
        deferred_no_need: list[dict[str, Any]] = []
        for device in schedulable_flexible:
            profile = self._profile(device)
            need = self._device_need_evidence(device, profile)
            enriched = dict(device)
            enriched["_need_evidence"] = need
            need_diagnostics.append({
                "device_id": device.get("id"),
                "device_name": device.get("name") or device.get("id"),
                "device_type": device.get("type") or "custom",
                **need,
            })
            if need.get("should_schedule_now"):
                schedulable_flexible.append(enriched)
            else:
                deferred_no_need.append({
                    "device_id": device.get("id"),
                    "device_name": device.get("name") or device.get("id"),
                    "device_type": device.get("type") or "custom",
                    "need_evidence": need,
                    "profile_source": profile.get("profile_source"),
                    "quantification_supported": bool(profile.get("quantification_supported")),
                })

        reserved: dict[str, float] = {}
        schedule: list[dict[str, Any]] = []
        unscheduled: list[dict[str, Any]] = []

        candidate_diagnostics: list[dict[str, Any]] = []
        for device in schedulable_flexible:
            profile = self._profile(device)
            power, runtime, energy = profile["power_w"], profile["runtime_minutes"], profile["energy_kwh"]
            hours_needed = max(1, int((runtime + 59) // 60))
            candidates = []
            total_blocks = max(0, len(raw_slots) - hours_needed + 1)
            rejected_by_constraints = 0
            for i in range(0, total_blocks):
                block = raw_slots[i:i + hours_needed]
                start, end = block[0]["start"], block[-1]["start"] + timedelta(hours=1)
                if not self._allowed(device, start, end):
                    rejected_by_constraints += 1
                    continue
                available = [max(0.0, x["surplus_w"] - reserved.get(x["start"].isoformat(), 0.0)) for x in block]
                covered_w = sum(min(power, x) for x in available) / hours_needed
                solar_share = min(1.0, covered_w / power)
                grid_energy = energy * (1.0 - solar_share)
                exported_energy_avoided = energy * solar_share
                cost = grid_energy * import_rate + exported_energy_avoided * export_rate if tariff_enabled and profile["quantification_supported"] else None
                saving = energy * import_rate - cost if cost is not None else None
                continuity = min(available) / power if available else 0.0
                samples = sum(x["sample_count"] for x in block) / hours_needed
                priority = self.PRIORITY_WEIGHT.get(str(device.get("priority") or "medium").lower(), 15.0)
                score = solar_share * 65 + min(continuity, 1.0) * 15 + min(samples / 20, 1.0) * 10 + priority
                candidates.append((score, start, end, block, solar_share, cost, saving))
            candidate_diagnostics.append({
                "device_id": device.get("id"),
                "device_name": device.get("name") or device.get("id"),
                "device_type": device.get("type") or "custom",
                "hours_needed": hours_needed,
                "total_forecast_blocks": total_blocks,
                "constraint_rejected_blocks": rejected_by_constraints,
                "candidate_blocks": len(candidates),
                "profile_source": profile.get("profile_source"),
                "quantification_supported": profile.get("quantification_supported"),
            })
            if not candidates:
                unscheduled.append({
                    "device_id": device.get("id"), "device_name": device.get("name"), "device_type": device.get("type") or "custom",
                    "role": self.ROLE_LABELS.get(str(device.get("type") or "custom"), str(device.get("type") or "custom").replace("_", " ").title()),
                    "reason": "No forecast window satisfies the available timing constraints.",
                    "profile_evidence": profile,
                })
                continue
            score, start, end, block, solar_share, cost, saving = max(candidates, key=lambda x: x[0])
            for slot in block:
                key = slot["start"].isoformat()
                reserved[key] = reserved.get(key, 0.0) + power
            confidence = int(max(35, min(96, 45 + solar_share * 35 + min(sum(x["sample_count"] for x in block) / max(hours_needed, 1), 20) * 0.8)))
            if not profile["quantification_supported"]:
                confidence = min(confidence, 72)
            reason = (f"Uses an estimated {solar_share * 100:.0f}% forecast solar coverage across a continuous {runtime}-minute window."
                      if solar_share > 0 else "Selected as the least-cost available window within the forecast horizon.")
            if profile["assumption"]:
                reason += f" {profile['assumption']}"
            dtype = str(device.get("type") or "custom")
            item = {
                "device_id": device.get("id"), "device_name": device.get("name") or device.get("id"),
                "device_type": dtype, "role": self.ROLE_LABELS.get(dtype, dtype.replace("_", " ").title()), "icon": device.get("icon"),
                "need_evidence": device.get("_need_evidence") or {},
                "need_status": (device.get("_need_evidence") or {}).get("status"),
                "should_schedule_now": True,
                "priority": device.get("priority") or "medium", "suggested_start": start.isoformat(),
                "suggested_end": end.isoformat(), "duration_minutes": runtime,
                "expected_power_w": round(power, 1), "expected_energy_kwh": round(energy, 3),
                "solar_coverage_percent": round(solar_share * 100, 1),
                "estimated_cost": round(cost, 3) if cost is not None else None,
                "estimated_saving": round(saving, 3) if saving is not None else None,
                "currency": currency, "confidence_percent": confidence, "score": round(score, 1),
                "weather_condition": block[0].get("condition"), "reason": reason,
                "mode": "recommendation_only", "constraints_applied": any(device.get(k) for k in ("earliest_start", "schedule_earliest", "deadline", "schedule_deadline", "latest_end", "allowed_start_hours", "quiet_hours")),
                "profile_evidence": {
                    "source": profile["profile_source"], "registered_fields": profile["registered_fields"],
                    "missing_evidence": profile.get("missing_evidence", []),
                    "qualification_rule": profile.get("qualification_rule"),
                    "evidence_confidence_percent": profile.get("evidence_confidence_percent"),
                    "historical_profile": ({
                        "status": (profile.get("historical_evidence") or {}).get("status"),
                        "active_days": (profile.get("historical_evidence") or {}).get("active_days"),
                        "typical_energy_kwh": (profile.get("historical_evidence") or {}).get("typical_energy_kwh"),
                        "typical_runtime_minutes": (profile.get("historical_evidence") or {}).get("typical_runtime_minutes"),
                        "typical_power_w": (profile.get("historical_evidence") or {}).get("typical_power_w"),
                        "energy_relative_spread": (profile.get("historical_evidence") or {}).get("energy_relative_spread"),
                        "runtime_relative_spread": (profile.get("historical_evidence") or {}).get("runtime_relative_spread"),
                        "power_relative_spread": (profile.get("historical_evidence") or {}).get("power_relative_spread"),
                        "confidence_percent": (profile.get("historical_evidence") or {}).get("confidence_percent"),
                        "aligned_recorder_runtime_days": (profile.get("historical_evidence") or {}).get("aligned_recorder_runtime_days"),
                        "aligned_datalake_runtime_days": (profile.get("historical_evidence") or {}).get("aligned_datalake_runtime_days"),
                        "missing_evidence": (profile.get("historical_evidence") or {}).get("missing_evidence") or [],
                        "source_diagnostics": (profile.get("historical_evidence") or {}).get("source_diagnostics"),
                    } if profile.get("historical_evidence") else None),
                    "quantification_supported": profile["quantification_supported"], "assumption": profile["assumption"],
                },
                "quantification_supported": profile["quantification_supported"],
                "planning_evidence_quality": "supported" if profile["quantification_supported"] else "assumption_limited",
            }
            schedule.append(item)

        # Calendar-specific tomorrow advisory plan. This is intentionally
        # independent from the rolling 48-hour schedule above: today's chosen
        # windows do not reserve tomorrow's forecast capacity. It consumes the
        # same canonical Forecast rows and registered constraints, and it does
        # not create a second forecast or automatic schedule.
        local_today = dt_util.as_local(now).date()
        tomorrow_date = local_today + timedelta(days=1)
        tomorrow_slots = [
            x for x in raw_slots
            if dt_util.as_local(x["start"]).date() == tomorrow_date
        ]
        tomorrow_reserved: dict[str, float] = {}
        tomorrow_plan: list[dict[str, Any]] = []
        tomorrow_diagnostics: list[dict[str, Any]] = []

        for device in flexible:
            profile = self._profile(device)
            power, runtime, energy = profile["power_w"], profile["runtime_minutes"], profile["energy_kwh"]
            hours_needed = max(1, int((runtime + 59) // 60))
            candidates = []
            total_blocks = max(0, len(tomorrow_slots) - hours_needed + 1)
            rejected_by_constraints = 0
            for i in range(0, total_blocks):
                block = tomorrow_slots[i:i + hours_needed]
                start, end = block[0]["start"], block[-1]["start"] + timedelta(hours=1)
                # Keep every block entirely inside tomorrow's local calendar day.
                if dt_util.as_local(end - timedelta(seconds=1)).date() != tomorrow_date:
                    continue
                if not self._allowed(device, start, end):
                    rejected_by_constraints += 1
                    continue
                available = [
                    max(0.0, x["surplus_w"] - tomorrow_reserved.get(x["start"].isoformat(), 0.0))
                    for x in block
                ]
                covered_w = sum(min(power, x) for x in available) / hours_needed
                solar_share = min(1.0, covered_w / power)
                grid_energy = energy * (1.0 - solar_share)
                exported_energy_avoided = energy * solar_share
                cost = (
                    grid_energy * import_rate + exported_energy_avoided * export_rate
                    if tariff_enabled and profile["quantification_supported"] else None
                )
                saving = energy * import_rate - cost if cost is not None else None
                continuity = min(available) / power if available else 0.0
                samples = sum(x["sample_count"] for x in block) / hours_needed
                priority = self.PRIORITY_WEIGHT.get(str(device.get("priority") or "medium").lower(), 15.0)
                score = solar_share * 65 + min(continuity, 1.0) * 15 + min(samples / 20, 1.0) * 10 + priority
                candidates.append((score, start, end, block, solar_share, cost, saving))

            tomorrow_diagnostics.append({
                "device_id": device.get("id"),
                "device_name": device.get("name") or device.get("id"),
                "device_type": device.get("type") or "custom",
                "total_forecast_blocks": total_blocks,
                "constraint_rejected_blocks": rejected_by_constraints,
                "candidate_blocks": len(candidates),
            })
            if not candidates:
                continue

            score, start, end, block, solar_share, cost, saving = max(candidates, key=lambda x: x[0])
            for slot in block:
                key = slot["start"].isoformat()
                tomorrow_reserved[key] = tomorrow_reserved.get(key, 0.0) + power

            confidence = int(max(35, min(96, 45 + solar_share * 35 + min(sum(x["sample_count"] for x in block) / max(hours_needed, 1), 20) * 0.8)))
            if not profile["quantification_supported"]:
                confidence = min(confidence, 72)
            dtype = str(device.get("type") or "custom")
            tomorrow_plan.append({
                "device_id": device.get("id"),
                "device_name": device.get("name") or device.get("id"),
                "device_type": dtype,
                "role": self.ROLE_LABELS.get(dtype, dtype.replace("_", " ").title()),
                "need_evidence": device.get("_need_evidence") or {},
                "need_status": (device.get("_need_evidence") or {}).get("status"),
                "should_schedule_now": True,
                "priority": device.get("priority") or "medium",
                "suggested_start": start.isoformat(),
                "suggested_end": end.isoformat(),
                "duration_minutes": runtime,
                "expected_energy_kwh": round(energy, 3),
                "solar_coverage_percent": round(solar_share * 100, 1),
                "estimated_saving": round(saving, 3) if saving is not None else None,
                "currency": currency,
                "confidence_percent": confidence,
                "score": round(score, 1),
                "quantification_supported": profile["quantification_supported"],
                "planning_evidence_quality": "supported" if profile["quantification_supported"] else "assumption_limited",
                "profile_evidence": {
                    "source": profile["profile_source"],
                    "registered_fields": profile["registered_fields"],
                    "missing_evidence": profile.get("missing_evidence", []),
                    "qualification_rule": profile.get("qualification_rule"),
                    "evidence_confidence_percent": profile.get("evidence_confidence_percent"),
                    "historical_profile": ({
                        "status": (profile.get("historical_evidence") or {}).get("status"),
                        "active_days": (profile.get("historical_evidence") or {}).get("active_days"),
                        "typical_energy_kwh": (profile.get("historical_evidence") or {}).get("typical_energy_kwh"),
                        "typical_runtime_minutes": (profile.get("historical_evidence") or {}).get("typical_runtime_minutes"),
                        "typical_power_w": (profile.get("historical_evidence") or {}).get("typical_power_w"),
                        "energy_relative_spread": (profile.get("historical_evidence") or {}).get("energy_relative_spread"),
                        "runtime_relative_spread": (profile.get("historical_evidence") or {}).get("runtime_relative_spread"),
                        "power_relative_spread": (profile.get("historical_evidence") or {}).get("power_relative_spread"),
                        "confidence_percent": (profile.get("historical_evidence") or {}).get("confidence_percent"),
                        "aligned_recorder_runtime_days": (profile.get("historical_evidence") or {}).get("aligned_recorder_runtime_days"),
                        "aligned_datalake_runtime_days": (profile.get("historical_evidence") or {}).get("aligned_datalake_runtime_days"),
                        "missing_evidence": (profile.get("historical_evidence") or {}).get("missing_evidence") or [],
                        "source_diagnostics": (profile.get("historical_evidence") or {}).get("source_diagnostics"),
                    } if profile.get("historical_evidence") else None),
                    "quantification_supported": profile["quantification_supported"],
                    "assumption": profile["assumption"],
                },
                "mode": "recommendation_only",
            })

        forecast_confidence = forecast.get("confidence_percent") or forecast.get("confidence")
        for item in schedule:
            evidence_rank = self._evidence_rank(item, forecast_confidence)
            item["evidence_rank_score"] = evidence_rank["score"]
            item["evidence_rank"] = evidence_rank
        for item in tomorrow_plan:
            evidence_rank = self._evidence_rank(item, forecast_confidence)
            item["evidence_rank_score"] = evidence_rank["score"]
            item["evidence_rank"] = evidence_rank

        tomorrow_plan.sort(key=lambda x: (-self._number(x.get("evidence_rank_score"), self._number(x.get("score"))), -self._number(x.get("score")), -self._number(x.get("solar_coverage_percent")), str(x.get("suggested_start") or "")))
        for rank, item in enumerate(tomorrow_plan, start=1):
            item["planning_rank"] = rank

        # Chronological schedule remains the canonical execution-order preview.
        schedule.sort(key=lambda x: x["suggested_start"])
        # Recommendation order is evidence-aware but safely falls back to the
        # original Scheduler score whenever no additional evidence exists.
        recommendation_order = sorted(schedule, key=lambda x: (-self._number(x.get("evidence_rank_score"), self._number(x.get("score"))), -self._number(x.get("score")), -self._number(x.get("solar_coverage_percent")), str(x.get("suggested_start") or "")))
        for rank, item in enumerate(recommendation_order, start=1):
            item["planning_rank"] = rank

        supported = [x for x in schedule if x.get("quantification_supported")]
        total_energy = round(sum(x["expected_energy_kwh"] for x in schedule), 3)
        supported_energy = round(sum(x["expected_energy_kwh"] for x in supported), 3)
        supported_solar_energy = round(sum(x["expected_energy_kwh"] * x["solar_coverage_percent"] / 100.0 for x in supported), 3)
        total_saving = (round(sum(x["estimated_saving"] for x in supported), 3)
                        if supported and all(x.get("estimated_saving") is not None for x in supported) else None)
        avg_solar = round(sum(x["solar_coverage_percent"] for x in schedule) / len(schedule), 1) if schedule else 0.0

        roles: dict[str, dict[str, Any]] = {}
        for item in recommendation_order:
            role = item["role"]
            bucket = roles.setdefault(role, {
                "role": role, "device_type": item["device_type"], "device_count": 0, "devices": [],
                "supported_energy_kwh": 0.0, "supported_solar_covered_energy_kwh": 0.0,
                "highest_score": 0.0, "best_window": None, "confidence_percent": 0,
            })
            bucket["device_count"] += 1
            bucket["devices"].append({"device_id": item.get("device_id"), "device_name": item.get("device_name"), "planning_rank": item.get("planning_rank"), "quantification_supported": item.get("quantification_supported")})
            if item.get("quantification_supported"):
                bucket["supported_energy_kwh"] += self._number(item.get("expected_energy_kwh"))
                bucket["supported_solar_covered_energy_kwh"] += self._number(item.get("expected_energy_kwh")) * self._number(item.get("solar_coverage_percent")) / 100.0
            item_rank_score = self._number(item.get("evidence_rank_score"), self._number(item.get("score")))
            if item_rank_score > bucket["highest_score"]:
                bucket["highest_score"] = item_rank_score
                bucket["best_window"] = item.get("suggested_start")
                bucket["confidence_percent"] = int(self._number(item.get("confidence_percent")))
        role_plan = sorted(roles.values(), key=lambda x: (-x["highest_score"], str(x["role"])))
        for rank, row in enumerate(role_plan, start=1):
            row["planning_rank"] = rank
            row["supported_energy_kwh"] = round(row["supported_energy_kwh"], 3)
            row["supported_solar_covered_energy_kwh"] = round(row["supported_solar_covered_energy_kwh"], 3)
            row["highest_score"] = round(row["highest_score"], 1)

        limitations = []
        assumed_count = sum(1 for x in schedule if not x.get("quantification_supported"))
        qualification_diagnostics = []
        for item in recommendation_order:
            evidence = item.get("profile_evidence") or {}
            historical = evidence.get("historical_profile") if isinstance(evidence.get("historical_profile"), dict) else {}
            qualification_diagnostics.append({
                "device_id": item.get("device_id"),
                "device_name": item.get("device_name"),
                "device_type": item.get("device_type"),
                "quantification_supported": bool(item.get("quantification_supported")),
                "profile_source": evidence.get("source"),
                "evidence_confidence_percent": evidence.get("evidence_confidence_percent"),
                "registered_fields": evidence.get("registered_fields") or [],
                "missing_evidence": evidence.get("missing_evidence") or [],
                "qualification_rule": evidence.get("qualification_rule"),
                "historical_status": historical.get("status"),
                "historical_active_days": historical.get("active_days"),
                "historical_maturity_percent": historical.get("maturity_percent"),
                "historical_active_day_frequency_percent": historical.get("active_day_frequency_percent"),
                "historical_typical_energy_kwh": historical.get("typical_energy_kwh"),
                "historical_typical_runtime_minutes": historical.get("typical_runtime_minutes"),
                "historical_typical_power_w": historical.get("typical_power_w"),
                "historical_energy_relative_spread": historical.get("energy_relative_spread"),
                "historical_runtime_relative_spread": historical.get("runtime_relative_spread"),
                "historical_power_relative_spread": historical.get("power_relative_spread"),
                "historical_confidence_percent": historical.get("confidence_percent"),
                "historical_aligned_recorder_runtime_days": historical.get("aligned_recorder_runtime_days"),
                "historical_aligned_datalake_runtime_days": historical.get("aligned_datalake_runtime_days"),
                "historical_missing_evidence": historical.get("missing_evidence") or [],
                "source_status": (historical.get("source_diagnostics") or {}).get("status"),
                "power_entity": ((historical.get("source_diagnostics") or {}).get("power") or {}).get("entity_id"),
                "power_entity_available": ((historical.get("source_diagnostics") or {}).get("power") or {}).get("available"),
                "energy_entity": ((historical.get("source_diagnostics") or {}).get("energy") or {}).get("entity_id"),
                "energy_entity_available": ((historical.get("source_diagnostics") or {}).get("energy") or {}).get("available"),
                "state_entity": ((historical.get("source_diagnostics") or {}).get("state") or {}).get("entity_id"),
                "state_entity_available": ((historical.get("source_diagnostics") or {}).get("state") or {}).get("available"),
                "recorder_energy_day_count": (historical.get("source_diagnostics") or {}).get("recorder_energy_day_count"),
                "data_lake_device_day_count": (historical.get("source_diagnostics") or {}).get("data_lake_device_day_count"),
                "data_lake_energy_day_count": (historical.get("source_diagnostics") or {}).get("data_lake_energy_day_count"),
                "data_lake_runtime_day_count": (historical.get("source_diagnostics") or {}).get("data_lake_runtime_day_count"),
                "data_lake_combined_profile_day_count": (historical.get("source_diagnostics") or {}).get("data_lake_combined_profile_day_count"),
                "data_lake_sample_day_count": (historical.get("source_diagnostics") or {}).get("data_lake_sample_day_count"),
                "source_blocking_reasons": (historical.get("source_diagnostics") or {}).get("blocking_reasons") or [],
            })
        if assumed_count:
            limitations.append(f"{assumed_count} planned load(s) use type-default or partial profiles. Zeus may rank their windows, but withholds their kWh/CHF from Opportunity Quantification until sufficient device profile evidence exists.")
        if not flexible:
            limitations.append("No registered flexible loads are available to plan.")
        if flexible and not schedulable_flexible:
            limitations.append("Flexible loads exist, but none has current need-to-run evidence. Zeus will not recommend running a device merely because solar is available.")
        if schedulable_flexible and not raw_slots:
            limitations.append("Canonical future forecast slots are unavailable, so no flexible-load window can be recommended.")

        status = "Ready" if raw_slots else "Waiting"
        summary = (
            f"Planned {len(schedule)} need-supported flexible load(s); {len(supported)} have sufficient profile evidence for quantified opportunity, with {avg_solar:.0f}% average forecast solar coverage."
            if schedule else
            ("Flexible loads are registered, but none currently has explicit need-to-run evidence." if flexible and not schedulable_flexible else
             "No flexible-load candidate window is available in the rolling 48-hour canonical forecast horizon." if schedulable_flexible else
             "No flexible-load plan yet; register a flexible device.")
        )
        self.last = {
            "status": status, "engine": "Intelligent Scheduler", "version": self.VERSION,
            "foundation": "Adaptive Energy Optimization · Flexible Load Planning",
            "mode": "recommendation_only", "horizon_hours": 48, "horizon_start": (raw_slots[0]["start"].isoformat() if raw_slots else None), "horizon_end": (raw_slots[-1]["start"].isoformat() if raw_slots else None), "generated_at": now.isoformat(),
            "plan_count": len(schedule), "schedule_count": len(schedule), "plan": schedule, "schedule": schedule,
            "recommended_order": recommendation_order, "role_plan": role_plan,
            "tomorrow_date": tomorrow_date.isoformat(),
            "tomorrow_plan": tomorrow_plan,
            "tomorrow_plan_count": len(tomorrow_plan),
            "tomorrow_candidate_diagnostics": tomorrow_diagnostics,
            "unscheduled_device_count": len(unscheduled), "unscheduled": unscheduled,
            "flexible_device_count": len(flexible),
            "need_supported_device_count": len(schedulable_flexible),
            "deferred_no_need_device_count": len(deferred_no_need),
            "deferred_no_need_plan": deferred_no_need,
            "device_need_diagnostics": need_diagnostics,
            "device_need_policy": "A flexible load is actionable only when explicit current need/deadline evidence exists. Historical cadence and available solar are not enough.",
            "total_planned_energy_kwh": total_energy,
            "quantified_planned_energy_kwh": supported_energy,
            "quantified_solar_covered_energy_kwh": supported_solar_energy,
            "quantified_device_count": len(supported), "assumption_limited_device_count": assumed_count,
            "qualification_diagnostics": qualification_diagnostics,
            "qualification_rule": "registered_energy_requirement OR registered_power_plus_runtime OR qualified_device_analytics_historical_profile",
            "average_solar_coverage_percent": avg_solar, "estimated_total_saving": total_saving,
            "currency": currency, "tariff_aware": tariff_enabled,
            "forecast_confidence": forecast.get("confidence_percent") or forecast.get("confidence"),
            "candidate_diagnostics": {
                "slots": slot_diagnostics,
                "classification": classification_diagnostics,
                "registry_enabled_device_count": len(devices),
                "classified_flexible_device_count": len(flexible),
                "devices": candidate_diagnostics,
                "all_candidates_blocked_by_constraints": bool(candidate_diagnostics) and all(
                    d.get("candidate_blocks", 0) == 0 and d.get("constraint_rejected_blocks", 0) >= d.get("total_forecast_blocks", 0) and d.get("total_forecast_blocks", 0) > 0
                    for d in candidate_diagnostics
                ),
            },
            "optimizer_context": optimizer.get("best_action"), "summary": summary,
            "method": "Continuous-window allocation using canonical forecast surplus, optional configured tariffs, registered-device priority/timing constraints and evidence-labeled device profiles.",
            "recommendation_ranking_method": "Evidence-aware advisory re-ranking: original Scheduler score + qualified-profile evidence + bounded historical maturity + forecast confidence + registered constraints + tariff value only when quantified. Original Scheduler score remains fallback.",
            "planning_policy": "Flexible classification only means a load can be planned. Actionable planning additionally requires explicit current need/deadline evidence. Available solar and historical cadence alone never create a need-to-run recommendation. Default profiles may rank only after the need gate and cannot create quantified kWh/CHF opportunity.",
            "limitations": limitations,
            "safety": "Recommendation only. Zeus does not call services, start devices, change schedules or modify registry data.",
        }
        self.event_bus.publish("IntelligentScheduleUpdated", "SchedulerEngine", {
            "scheduled": len(schedule), "quantified": len(supported), "assumption_limited": assumed_count,
            "unscheduled": len(unscheduled), "horizon_hours": 48, "recommendation_only": True,
        })
        return self.last

    def summary(self) -> dict[str, Any]:
        return self.last


class DeviceAnalyticsEngine:
    """Per-device energy, runtime and period analytics from stored daily summaries."""

    def __init__(self, hass, event_bus, data_lake, registry) -> None:
        self.hass = hass
        self.event_bus = event_bus
        self.data_lake = data_lake
        self.registry = registry
        self.last = {"status": "Waiting", "devices": []}
        self._recorder_days: dict[str, dict[str, float]] = {}
        self._recorder_status: dict[str, Any] = {"status": "Not loaded", "entity_count": 0, "row_count": 0}
        self._cop_statistics: dict[str, dict[str, Any]] = {}
        self._cop_statistics_status: dict[str, Any] = {"status": "Not loaded", "entity_count": 0, "row_count": 0}
        self._compressor_history: dict[str, dict[str, Any]] = {}
        self._compressor_counters: dict[str, dict[str, Any]] = {}
        self._compressor_power_evidence: dict[str, dict[str, Any]] = {}
        self._compressor_power_debug: dict[str, dict[str, Any]] = {}
        self._compressor_history_status: dict[str, Any] = {"status": "Not loaded", "entity_count": 0, "row_count": 0}
        self._hp_total_input_reader = HeatPumpRecorderReader(hass)
        self._hp_total_input_evidence: dict[str, dict[str, Any]] = {}
        self._hp_total_input_last_refresh_at: datetime | None = None
        self._hp_total_input_last_error: str | None = None


    async def async_refresh_total_input_efficiency(self, start, end) -> dict[str, dict[str, Any]]:
        """Optional, explicitly scheduled read-only Recorder evidence refresh.

        Never call this from the high-frequency synchronous refresh(). A future
        scheduler should provide aligned, completed hourly boundaries, and
        period-specific windows. This method does not alter energy totals.
        """
        results: dict[str, dict[str, Any]] = {}
        for device in self.registry.data.get("devices", []):
            if str(device.get("type") or "") != "heat_pump":
                continue
            device_id = str(device.get("id") or "").strip()
            if not device_id:
                continue
            results[device_id] = await self._hp_total_input_reader.get(device, start, end)
        self._hp_total_input_evidence = results
        return results

    async def async_refresh_total_input_periods(self, now, tz_name: str, periods=("day", "week", "month", "year"), *, device_id: str | None = None) -> dict[str, dict[str, Any]]:
        """Collect independent period evidence without publishing stale concurrent results."""
        windows = completed_period_windows(now, tz_name)
        allowed = {"day", "week", "month", "year"}
        if any(period not in allowed for period in periods):
            raise ValueError("Unknown efficiency reporting period")
        devices = [device for device in self.registry.data.get("devices", [])
                   if str(device.get("type") or "") == "heat_pump" and device.get("id")]
        if device_id is not None:
            devices = [device for device in devices if str(device["id"]) == device_id]
            if not devices:
                raise ValueError("Unknown registered heat pump device")
        # Reserve a monotonically increasing request token before the first await.
        # Tokens are scoped to each device and period; independent periods cannot
        # suppress each other. A failed newer request does not destroy valid evidence.
        tokens = getattr(self, "_hp_total_input_request_tokens", None)
        if tokens is None:
            tokens = {}
            self._hp_total_input_request_tokens = tokens
        requests = []
        for device in devices:
            device_id = str(device["id"])
            for period in periods:
                key = (device_id, period)
                token = tokens.get(key, 0) + 1
                tokens[key] = token
                requests.append((device, device_id, period, token))
        for device, device_id, period, token in requests:
            start, end = windows[period]
            if start >= end:
                candidate = {"status": "no_completed_hours", "value": None}
            else:
                candidate = await self._hp_total_input_reader.get(device, start, end, allow_partial_year=(period == "year"))
            # A newer request for the same device/period has started. Its result
            # takes precedence, regardless of completion order.
            if tokens.get((device_id, period)) != token:
                continue
            existing = getattr(self, "_hp_total_input_evidence", None) or {}
            current = existing.get(device_id, {}).get(period)
            if (isinstance(candidate, dict)
                    and candidate.get("status") in {"error", "recorder_error", "service_error"}
                    and isinstance(current, dict) and current.get("status") == "ready"):
                continue
            merged = {key: dict(values) for key, values in existing.items()}
            merged.setdefault(device_id, {})[period] = candidate
            self._hp_total_input_evidence = merged
        return getattr(self, "_hp_total_input_evidence", {}) or {}

    async def async_refresh_total_input_if_due(self, now=None, *, min_interval_seconds=900, periods=("day", "week", "month")) -> bool:
        """Explicit low-frequency entry point; caller invokes from a safe async lifecycle.

        Annual history is deliberately excluded from automatic refresh. This
        method never changes existing energy or compressor measurements.
        """
        now = now or dt_util.now()
        if self._hp_total_input_last_refresh_at is not None:
            elapsed = (now - self._hp_total_input_last_refresh_at).total_seconds()
            if 0 <= elapsed < min_interval_seconds:
                return False
        self._hp_total_input_last_refresh_at = now
        try:
            tz_name = str(getattr(self.hass.config, "time_zone", "UTC") or "UTC")
            await self.async_refresh_total_input_periods(now, tz_name, periods=periods)
            self._hp_total_input_last_error = None
        except Exception as exc:
            self._hp_total_input_last_error = type(exc).__name__
            # Keep the last valid evidence rather than replacing it with zero.
        return True

    async def async_refresh_recorder_energy(self) -> None:
        """Load authoritative daily energy for every registered device.

        Cumulative total_increasing meters use Recorder's daily change. Daily
        reset/measurement meters use the daily maximum (or final state).
        """
        devices = [d for d in self.registry.data.get("devices", []) if is_consuming_load(d) and d.get("energy_entity")]
        # v14.8.6-alpha.15: Recorder energy is also required for every explicitly
        # mapped Heat Pump circuit energy meter. These sensors are commonly
        # total_increasing lifetime counters; their raw HA state must never be
        # presented as Today/Week/Month/Year consumption or generation.
        recorder_sources: list[dict[str, Any]] = list(devices)
        hp_period_energy_keys = (
            "heating_electrical_energy_entity", "heating_thermal_energy_entity",
            "dhw_electrical_energy_entity", "dhw_thermal_energy_entity",
            "cooling_electrical_energy_entity", "cooling_thermal_energy_entity",
            # Legacy circuit mappings remain supported as Recorder sources.
            "heating_energy_entity", "dhw_energy_entity", "cooling_energy_entity",
        )
        for device in self.registry.data.get("devices", []):
            if str(device.get("type") or "") != "heat_pump":
                continue
            for key in hp_period_energy_keys:
                entity_id = str(device.get(key) or "").strip()
                if entity_id:
                    recorder_sources.append({"energy_entity": entity_id, "energy_type": "auto"})
        entity_ids = list(dict.fromkeys(str(d.get("energy_entity")) for d in recorder_sources if d.get("energy_entity")))
        if not entity_ids:
            self._recorder_days = {}
            self._recorder_status = {"status": "No mapped device energy entities", "entity_count": 0, "row_count": 0}
            await self._async_refresh_cop_statistics()
            await self._async_refresh_compressor_history()
            await self._async_refresh_compressor_counters()
            await self._async_refresh_compressor_power_evidence()
            return
        try:
            now = dt_util.now()
            analysis_start_local = dt_util.start_of_local_day(now - timedelta(days=401))
            # Fetch one extra completed day as a warm-up baseline. Recorder can
            # report the first `change` bucket of a newly-created cumulative
            # statistic as its raw cumulative sum when no previous bucket exists.
            # We must never interpret that baseline as one day of energy.
            start_local = dt_util.start_of_local_day(now - timedelta(days=402))
            today_start = dt_util.start_of_local_day(now)
            today_end = dt_util.start_of_local_day(now + timedelta(days=1)) - timedelta(microseconds=1)

            # Completed local days use Recorder day buckets. The current day is
            # queried separately at hour resolution, matching Home Assistant's
            # Energy-window semantics and avoiding a lagging/incomplete day bucket.
            history_response = await self.hass.services.async_call(
                "recorder", "get_statistics",
                {
                    "statistic_ids": entity_ids,
                    "start_time": start_local,
                    "end_time": today_start,
                    "period": "day",
                    "types": ["change", "sum", "max", "state"],
                    "units": {"energy": "kWh"},
                },
                blocking=True, return_response=True,
            )
            today_response = await self.hass.services.async_call(
                "recorder", "get_statistics",
                {
                    "statistic_ids": entity_ids,
                    "start_time": today_start,
                    "end_time": today_end,
                    "period": "hour",
                    "types": ["change", "sum", "max", "state"],
                    "units": {"energy": "kWh"},
                },
                blocking=True, return_response=True,
            )
            raw_history = (history_response or {}).get("statistics", history_response or {})
            raw_today = (today_response or {}).get("statistics", today_response or {})
            result: dict[str, dict[str, float]] = {}
            recorder_fallbacks: dict[str, str] = {}
            today_methods: dict[str, str] = {}

            for device in recorder_sources:
                entity_id = str(device.get("energy_entity"))
                state = self.hass.states.get(entity_id)
                state_class = str((state.attributes.get("state_class") if state else "") or "").lower()
                friendly = str((state.attributes.get("friendly_name") if state else "") or "").lower()
                configured_type = str(device.get("energy_type") or "auto").lower()
                identifier = f"{entity_id.lower()} {friendly}"
                daily_meter = configured_type == "daily" or (configured_type != "total_increasing" and state_class != "total_increasing" and (state_class == "measurement" or any(
                    token in identifier for token in ("today", "daily", "day_energy", "energy_day", "daily_energy")
                )))

                rows = [r for r in list((raw_history or {}).get(entity_id) or []) if isinstance(r, dict)]
                rows.sort(key=lambda r: self._statistics_start_datetime(r.get("start")) or datetime.min.replace(tzinfo=timezone.utc))

                # Completed days: use Recorder change for cumulative meters, with
                # a reset-safe Recorder-sum growth fallback where change is absent.
                previous_sum: float | None = None
                previous_date = None
                seen_days = set()
                used_sum_growth = False
                for row in rows:
                    stamp = self._statistics_start_datetime(row.get("start"))
                    if stamp is None:
                        continue
                    day = dt_util.as_local(stamp).date()
                    if day >= now.date():
                        continue
                    key = day.isoformat()
                    if day in seen_days:
                        result.get(entity_id, {}).pop(key, None)
                        previous_sum = None
                        previous_date = None
                        continue
                    seen_days.add(day)
                    adjacent = previous_date == day - timedelta(days=1)
                    previous_date = day
                    if daily_meter:
                        value = self._num_stat(row.get("max"))
                        if value is None:
                            value = self._num_stat(row.get("state"))
                    else:
                        current_sum = self._num_stat(row.get("sum"))
                        value = self._num_stat(row.get("change")) if adjacent else None
                        if adjacent and value is None and current_sum is not None and previous_sum is not None:
                            growth = current_sum - previous_sum
                            value = growth if growth >= 0 else None
                            used_sum_growth |= value is not None
                        previous_sum = current_sum
                    if value is not None and value >= 0:
                        result.setdefault(entity_id, {})[key] = round(value, 4)

                # Current local day: aggregate hourly Recorder evidence instead of
                # trusting an incomplete day bucket. For total_increasing meters,
                # sum hourly changes exactly like HA Energy. For daily-reset /
                # measurement meters, take the highest available hourly max/state.
                today_rows = [r for r in list((raw_today or {}).get(entity_id) or []) if isinstance(r, dict)]
                today_value: float | None = None
                if daily_meter:
                    candidates: list[float] = []
                    for row in today_rows:
                        stamp = self._statistics_start_datetime(row.get("start"))
                        if stamp is None or dt_util.as_local(stamp).date() != now.date():
                            continue
                        value = self._num_stat(row.get("max"))
                        if value is None:
                            value = self._num_stat(row.get("state"))
                        if value is not None and value >= -0.001:
                            candidates.append(max(value, 0.0))
                    if candidates:
                        today_value = max(candidates)
                        today_methods[entity_id] = "hourly_recorder_daily_meter_max"
                else:
                    changes: list[float] = []
                    for row in today_rows:
                        stamp = self._statistics_start_datetime(row.get("start"))
                        if stamp is None or dt_util.as_local(stamp).date() != now.date():
                            continue
                        value = self._num_stat(row.get("change"))
                        if value is not None and value >= -0.001:
                            changes.append(max(value, 0.0))
                    if changes:
                        today_value = sum(changes)
                        today_methods[entity_id] = "hourly_recorder_change_sum"

                if today_value is not None:
                    result.setdefault(entity_id, {})[now.date().isoformat()] = round(max(today_value, 0.0), 4)

                if used_sum_growth:
                    recorder_fallbacks[entity_id] = "recorder_sum_growth"
            self._recorder_days = result
            self._recorder_status = {
                "status": "Ready", "entity_count": len(entity_ids),
                "row_count": sum(len(v) for v in result.values()),
                "source": "Home Assistant Recorder statistics · local-day aligned",
                "period_delta_method": "Completed local days use Recorder day evidence; current local day uses hourly Recorder evidence",
                "current_day_methods": dict(today_methods),
                "sum_growth_fallback_entities": dict(recorder_fallbacks),
            }
        except Exception as err:
            self._recorder_days = {}
            self._recorder_status = {
                "status": "Recorder statistics unavailable", "entity_count": len(entity_ids),
                "row_count": 0, "error": f"{type(err).__name__}: {err}",
            }

        await self._async_refresh_cop_statistics()
        await self._async_refresh_compressor_history()
        await self._async_refresh_compressor_counters()
        await self._async_refresh_compressor_power_evidence()

    async def _async_refresh_cop_statistics(self) -> None:
        """Load direct Heat Pump COP statistics from Home Assistant Recorder."""
        devices = [
            d for d in self.registry.data.get("devices", [])
            if str(d.get("type") or "") == "heat_pump"
            and str(d.get("cop_entity") or "").strip()
        ]
        entity_ids = list(dict.fromkeys(str(d.get("cop_entity")).strip() for d in devices))
        if not entity_ids:
            self._cop_statistics = {}
            self._cop_statistics_status = {
                "status": "No mapped Heat Pump COP entities",
                "entity_count": 0,
                "row_count": 0,
            }
            return

        try:
            now = dt_util.now()
            windows = canonical_period_windows(now)
            week_start = getattr(windows.get("week"), "start", None) or dt_util.start_of_local_day(now - timedelta(days=7))
            year_start = getattr(windows.get("year"), "start", None) or dt_util.start_of_local_day(now.replace(month=1, day=1))

            short_response = await self.hass.services.async_call(
                "recorder", "get_statistics",
                {
                    "statistic_ids": entity_ids,
                    "start_time": week_start,
                    "end_time": now + timedelta(minutes=1),
                    "period": "5minute",
                    "types": ["mean", "min", "max"],
                },
                blocking=True, return_response=True,
            )
            long_response = await self.hass.services.async_call(
                "recorder", "get_statistics",
                {
                    "statistic_ids": entity_ids,
                    "start_time": year_start,
                    "end_time": now + timedelta(minutes=1),
                    "period": "hour",
                    "types": ["mean", "min", "max"],
                },
                blocking=True, return_response=True,
            )

            short_raw = (short_response or {}).get("statistics", short_response or {})
            long_raw = (long_response or {}).get("statistics", long_response or {})
            result: dict[str, dict[str, Any]] = {}
            total_rows = 0

            def active_average(rows: list[dict[str, Any]], start: datetime, end: datetime) -> tuple[float | None, int]:
                values: list[float] = []
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    stamp = self._statistics_start_datetime(row.get("start"))
                    if stamp is None:
                        continue
                    local_stamp = dt_util.as_local(stamp)
                    if local_stamp < start or local_stamp >= end:
                        continue
                    mean = self._num_stat(row.get("mean"))
                    maximum = self._num_stat(row.get("max"))
                    if mean is None or maximum is None or mean <= 0 or maximum <= 0:
                        continue
                    values.append(mean)
                if not values:
                    return None, 0
                return round(sum(values) / len(values), 2), len(values)

            for entity_id in entity_ids:
                short_rows = [r for r in list((short_raw or {}).get(entity_id) or []) if isinstance(r, dict)]
                long_rows = [r for r in list((long_raw or {}).get(entity_id) or []) if isinstance(r, dict)]
                total_rows += len(short_rows) + len(long_rows)
                entity_periods: dict[str, Any] = {}

                for period in ("today", "week"):
                    window = windows.get(period)
                    start = getattr(window, "start", None)
                    end = min(getattr(window, "end", now) or now, now)
                    avg, count = active_average(short_rows, start, end) if start else (None, 0)
                    entity_periods[period] = {"average": avg, "bucket_count": count, "period": "5minute"}

                for period in ("month", "year"):
                    window = windows.get(period)
                    start = getattr(window, "start", None)
                    end = min(getattr(window, "end", now) or now, now)

                    # Home Assistant long-term hourly measurement means can be
                    # diluted by COP=0 inactive time inside the same hour. Zeus
                    # must not label that diluted hour mean as an active COP.
                    #
                    # Until a future canonical active-only long-period source is
                    # available, Month/Year intentionally remain unavailable.
                    # We still count positive Recorder hourly rows as evidence
                    # maturity so the UI can explain why the value is withheld.
                    _, evidence_count = active_average(long_rows, start, end) if start else (None, 0)
                    entity_periods[period] = {
                        "average": None,
                        "bucket_count": evidence_count,
                        "period": "hour",
                        "status": "withheld_inactive_dilution_risk",
                    }

                result[entity_id] = entity_periods

            self._cop_statistics = result
            self._cop_statistics_status = {
                "status": "Ready",
                "entity_count": len(entity_ids),
                "row_count": total_rows,
                "source": "Home Assistant Recorder statistics",
                "method": "Positive 5-minute Recorder mean buckets for Today/Week; Month/Year withheld because hourly means can include inactive COP=0 time.",
                "zero_policy": "COP 0.00 remains valid live state and is excluded from active-period averages.",
            }
        except Exception as err:
            self._cop_statistics = {}
            self._cop_statistics_status = {
                "status": "Recorder COP statistics unavailable",
                "entity_count": len(entity_ids),
                "row_count": 0,
                "error": f"{type(err).__name__}: {err}",
            }

    @staticmethod
    def _normalize_compressor_state(value: Any, state_map: dict[str, Any] | None = None) -> str | None:
        """Normalize compressor evidence without guessing numeric vendor enums.

        Text/binary states use the manufacturer-independent vocabulary. Numeric
        values other than canonical 0/1 are interpreted only when the selected
        device profile supplies an explicit map. This prevents vendor enums such
        as ``8`` from being silently treated as activity evidence.
        """
        state = str(value or "").strip().lower()
        mapping = {str(k).strip().lower(): str(v).strip().lower() for k, v in dict(state_map or {}).items()}
        mapped = mapping.get(state)
        if mapped in {"on", "running", "active"}:
            return "on"
        if mapped in {"off", "idle", "inactive", "stopped"}:
            return "off"
        if state in {"on", "true", "1", "running", "run", "active", "heating", "compressor_on"}:
            return "on"
        if state in {"off", "false", "0", "idle", "inactive", "stopped", "stop", "compressor_off"}:
            return "off"
        return None

    @staticmethod
    def _normalize_operating_mode(value: Any, state_map: dict[str, Any] | None = None) -> tuple[str, str]:
        """Return normalized Heat Pump mode context plus evidence reason."""
        raw = str(value or "").strip()
        state = raw.lower().replace("_", " ")
        mapping = {str(k).strip().lower(): str(v).strip() for k, v in dict(state_map or {}).items()}
        mapped = mapping.get(raw.lower())
        if mapped:
            target = mapped.strip().lower().replace("_", " ")
            if target in {"dhw", "domestic hot water", "hot water"}:
                return "DHW", f"Profile map translates raw operating mode {raw!r} to DHW."
            if target in {"cooling", "cool"}:
                return "Cooling", f"Profile map translates raw operating mode {raw!r} to Cooling."
            if target in {"heating", "heat"}:
                return "Heating", f"Profile map translates raw operating mode {raw!r} to Heating."
            if target in {"off"}:
                return "Off", f"Profile map translates raw operating mode {raw!r} to Off."
            if target in {"idle", "standby", "inactive"}:
                return "Idle", f"Profile map translates raw operating mode {raw!r} to Idle/Standby."
            if target in {"automatic", "auto", "scheduled", "mixed", "multi mode", "multi-mode"}:
                return "Automatic", f"Profile map identifies raw operating mode {raw!r} as a multi-mode schedule; it does not prove the current thermal activity."
        if any(token in state for token in ("dhw", "domestic hot water", "hot water", "warmwasser")):
            return "DHW", "Mapped operating-mode text identifies DHW."
        if any(token in state for token in ("cool", "cooling", "kühlen", "kuehlen")):
            return "Cooling", "Mapped operating-mode text identifies Cooling."
        if state in {"aus", "off"}:
            return "Off", "Mapped operating-mode text identifies Off."
        if any(token in state for token in ("heat", "heating", "heizen", "heiz")):
            return "Heating", "Mapped operating-mode text identifies Heating."
        if raw and re.fullmatch(r"[-+]?\d+(?:\.\d+)?", raw):
            return "Unavailable", f"Raw numeric operating mode {raw!r} requires an explicit device-profile state map; Zeus will not guess vendor enum semantics."
        if raw:
            return "Reported mode", "Mapped operating-mode text is preserved as evidence but does not match a normalized Heating/DHW/Cooling token."
        return "Unavailable", "No mapped operating-mode evidence is available."


    async def _async_refresh_compressor_counters(self) -> None:
        """Load mapped compressor runtime/start counters for today's delta.

        These optional mappings are authoritative when present. Zeus derives only
        the change since the local day boundary; it does not infer compressor
        activity from arbitrary power thresholds.
        """
        devices = [d for d in self.registry.data.get("devices", []) if str(d.get("type") or "") == "heat_pump"]
        ids = []
        for d in devices:
            for key in ("compressor_runtime_entity", "compressor_starts_entity"):
                eid = str(d.get(key) or "").strip()
                if eid:
                    ids.append(eid)
        ids = list(dict.fromkeys(ids))
        if not ids:
            self._compressor_counters = {}
            return
        now = dt_util.now()
        start_utc = dt_util.as_utc(dt_util.start_of_local_day(now))
        end_utc = dt_util.as_utc(now + timedelta(minutes=1))
        def _query():
            with session_scope(hass=self.hass, read_only=True) as session:
                # Request the complete state-change stream explicitly.  Starts and
                # completed cycles must be derived from the same raw compressor-power
                # evidence as runtime; do not rely on Recorder's default
                # significant-change filtering for transition accounting.
                return history.get_significant_states_with_session(
                    self.hass,
                    session,
                    start_utc,
                    end_utc,
                    ids,
                    filters=None,
                    include_start_time_state=True,
                    significant_changes_only=False,
                    minimal_response=False,
                    no_attributes=True,
                )
        try:
            raw = await get_instance(self.hass).async_add_executor_job(_query)
        except Exception:
            self._compressor_counters = {}
            return
        out = {}
        def delta(eid):
            rows = list((raw or {}).get(eid, []) or [])
            vals=[]
            for row in rows:
                try: vals.append(float(getattr(row, "state", "")))
                except (TypeError, ValueError): pass
            if len(vals) < 2 or vals[-1] < vals[0]:
                return None
            return vals[-1]-vals[0]
        for d in devices:
            item={}
            rid=str(d.get("compressor_runtime_entity") or "").strip()
            sid=str(d.get("compressor_starts_entity") or "").strip()
            if rid:
                value=delta(rid)
                st=self.hass.states.get(rid)
                unit=str((st.attributes.get("unit_of_measurement") if st else "") or "").strip().lower()
                if value is not None:
                    if unit in {"h","hr","hrs","hour","hours"}: value*=60.0
                    elif unit in {"s","sec","secs","second","seconds"}: value/=60.0
                    elif unit in {"d","day","days"}: value*=1440.0
                    # blank/minute units are already minutes; unknown units stay unavailable.
                    elif unit not in {"", "min", "mins", "minute", "minutes"}: value=None
                item["runtime_today_minutes"] = round(value,1) if value is not None else None
                item["runtime_entity"] = rid
            if sid:
                value=delta(sid)
                item["starts_today"] = int(round(value)) if value is not None else None
                item["starts_entity"] = sid
            out[str(d.get("id") or d.get("name") or "")] = item
        self._compressor_counters = out

    async def _async_refresh_compressor_power_evidence(self) -> None:
        """Derive today's compressor operation from an explicitly compressor-named power entity.

        This is a fallback only when no authoritative compressor-state transition
        stream is available. The ON threshold is learned from the entity's own
        Recorder distribution (standby cluster versus active cluster); Zeus does
        not apply a fixed manufacturer-independent watt threshold.
        """
        devices = [d for d in self.registry.data.get("devices", []) if str(d.get("type") or "") == "heat_pump"]
        candidates = []
        for d in devices:
            eid = str(d.get("power_entity") or "").strip()
            st = self.hass.states.get(eid) if eid else None
            friendly = str((st.attributes.get("friendly_name") if st else "") or "").lower()
            if eid and ("compressor" in eid.lower() or "compressor" in friendly or "verdichter" in friendly):
                candidates.append((d, eid))
        debug = {}
        for d in devices:
            key=str(d.get("id") or d.get("name") or "")
            eid=str(d.get("power_entity") or "").strip()
            st=self.hass.states.get(eid) if eid else None
            debug[key]={"device_key":key or None,"device_type":d.get("type"),"mapped_power_entity":eid or None,"entity_exists":bool(st),"candidate":bool(eid and ("compressor" in eid.lower() or "compressor" in str((st.attributes.get("friendly_name") if st else "") or "").lower() or "verdichter" in str((st.attributes.get("friendly_name") if st else "") or "").lower())),"status":"candidate" if eid else "no_power_entity","reason":None}
        # Publish mapping diagnostics immediately. If a later Recorder/history
        # processing step raises unexpectedly, the frontend must still show the
        # exact registry handoff rather than an empty diagnostic payload.
        self._compressor_power_debug = dict(debug)
        if not candidates:
            self._compressor_power_evidence = {}
            for item in debug.values(): item["reason"]="No explicitly compressor-named mapped power entity qualified."
            self._compressor_power_debug=debug
            return
        now = dt_util.now()
        today_start = dt_util.start_of_local_day(now)
        start_utc = dt_util.as_utc(today_start - timedelta(hours=6))
        today_start_utc = dt_util.as_utc(today_start)
        end_utc = dt_util.as_utc(now + timedelta(minutes=1))
        ids = list(dict.fromkeys(eid for _, eid in candidates))
        def _query():
            with session_scope(hass=self.hass, read_only=True) as session:
                return history.get_significant_states_with_session(
                    self.hass, session, start_utc, end_utc, ids, None, True, False, False, True
                )
        try:
            raw = await get_instance(self.hass).async_add_executor_job(_query)
        except Exception as err:
            self._compressor_power_evidence = {}
            for item in debug.values(): item.update({"status":"query_error","reason":f"{type(err).__name__}: {err}"})
            self._compressor_power_debug=debug
            return
        out = {}
        for device, eid in candidates:
            st = self.hass.states.get(eid)
            unit = str((st.attributes.get("unit_of_measurement") if st else "") or "W").strip().lower()
            rows=[]
            raw_rows=list((raw or {}).get(eid, []) or [])
            dbg=debug.setdefault(str(device.get("id") or device.get("name") or ""),{})
            dbg.update({"status":"processing","raw_row_count":len(raw_rows),"raw_keys":sorted(list((raw or {}).keys()))[:20],"unit":unit})
            self._compressor_power_debug = dict(debug)
            for row in raw_rows:
                try:
                    value=float(getattr(row,"state",""))
                except (TypeError,ValueError):
                    continue
                if unit == "kw": value *= 1000.0
                elif unit not in {"w","watt","watts"}: continue
                stamp=getattr(row,"last_changed",None) or getattr(row,"last_updated",None)
                if isinstance(stamp, str):
                    stamp = dt_util.parse_datetime(stamp)
                if stamp is not None:
                    try:
                        rows.append((dt_util.as_utc(stamp), max(0.0,value)))
                    except (TypeError, ValueError, AttributeError) as err:
                        dbg.setdefault("timestamp_errors", []).append(f"{type(err).__name__}: {err}")
            # Recorder normally returns chronological rows, but transition
            # accounting must not depend on backend ordering (MariaDB/PostgreSQL).
            rows.sort(key=lambda item: item[0])
            dbg["numeric_timestamped_rows"]=len(rows)
            if rows:
                dbg["first_timestamp"]=rows[0][0].isoformat(); dbg["last_timestamp"]=rows[-1][0].isoformat(); dbg["min_w"]=round(min(v for _,v in rows),1); dbg["max_w"]=round(max(v for _,v in rows),1)
            if len(rows) < 8:
                dbg.update({"status":"rejected","reason":"Fewer than 8 numeric timestamped Recorder rows."})
                continue
            # Recorder stores state *changes*, not uniformly sampled power. A simple
            # percentile over row count therefore over-weights a modulating compressor
            # (many changing active values) and under-weights long, flat standby periods.
            # Learn the standby/active clusters from *time-weighted* evidence instead.
            weighted=[]
            for i,(stamp,value) in enumerate(rows):
                nxt=rows[i+1][0] if i+1 < len(rows) else end_utc
                seconds=max(0.0,(nxt-stamp).total_seconds())
                if seconds > 0:
                    weighted.append((value,seconds))
            if not weighted:
                dbg.update({"status":"rejected","reason":"No positive time-weighted Recorder intervals."})
                continue
            weighted.sort(key=lambda item:item[0])
            total_weight=sum(weight for _,weight in weighted)
            def weighted_pct(q):
                target=total_weight*q
                acc=0.0
                for value,weight in weighted:
                    acc += weight
                    if acc >= target:
                        return value
                return weighted[-1][0]
            # Learn two power regimes directly from the compressor entity's own
            # recorded values.  Do not let the amount of elapsed OFF time later in
            # the day erase the active regime: Recorder stores state changes, so the
            # distribution of recorded power values is the stable evidence for the
            # two operating clusters, while elapsed time is used only for runtime.
            # Separate standby from compressor operation in log-power space.
            # Linear two-cluster k-means can split a modulating compressor into
            # "normal" and "high" power and incorrectly treat normal ~400 W
            # operation as OFF. log1p keeps the low standby regime distinct while
            # remaining fully self-calibrated to this entity.
            import math
            row_values=sorted(value for _,value in rows)
            log_values=[math.log1p(value) for value in row_values]
            low=float(log_values[0]); high=float(log_values[-1])
            if high <= low:
                dbg.update({"status":"rejected","reason":"Compressor power history contains only one observed level."})
                continue
            c0, c1 = low, high
            for _ in range(32):
                g0=[]; g1=[]
                for value in log_values:
                    (g0 if abs(value-c0) <= abs(value-c1) else g1).append(value)
                if not g0 or not g1:
                    break
                n0=sum(g0)/len(g0); n1=sum(g1)/len(g1)
                if abs(n0-c0) < 0.0001 and abs(n1-c1) < 0.0001:
                    c0, c1 = n0, n1
                    break
                c0, c1 = n0, n1
            standby_log, active_log = sorted((float(c0), float(c1)))
            standby=max(0.0, math.expm1(standby_log))
            active=max(0.0, math.expm1(active_log))
            if active <= standby:
                dbg.update({"status":"rejected","reason":"Compressor power history did not produce two distinct operating regimes."})
                continue
            threshold=max(0.0, math.expm1((standby_log+active_log)/2.0))
            dbg.update({"standby_cluster_w":round(standby,1),"active_cluster_w":round(active,1),"total_weight_seconds":round(total_weight,1),"classifier":"two_cluster_log_power"})

            # Two power clusters alone cannot establish a stopped compressor.
            # Require independent OFF evidence before publishing inferred cycles.
            # Until such evidence is available, keep the clusters diagnostic only.
            dbg.update({"status":"rejected", "reason":"Power clusters alone do not establish compressor standby; modulation may occupy both clusters.", "candidate_threshold_w":round(threshold,1)})
            continue
        self._compressor_power_evidence=out
        self._compressor_power_debug=debug

    async def _async_refresh_compressor_history(self) -> None:
        """Load timestamped Heat Pump compressor transitions from HA Recorder.

        This is evidence foundation only. Zeus derives observed transitions and
        completed-run durations, but intentionally does not diagnose short
        cycling or apply manufacturer-independent cycle thresholds here.
        """
        devices = [
            d for d in self.registry.data.get("devices", [])
            if str(d.get("type") or "") == "heat_pump"
        ]
        entity_devices = {str(d.get(key) or "").strip(): d for d in devices
                          for key in ("compressor_state_entity", "heating_active_entity")
                          if str(d.get(key) or "").strip()}
        entity_ids = list(entity_devices)
        heating_entities = {str(d.get("heating_active_entity") or "").strip() for d in devices}
        if not entity_ids:
            self._compressor_history = {}
            self._compressor_history_status = {
                "status": "No mapped Heat Pump compressor-state entities",
                "entity_count": 0,
                "row_count": 0,
            }
            return

        now = dt_util.now()
        start_local = dt_util.start_of_local_day(now - timedelta(days=7))
        today_start = dt_util.start_of_local_day(now)
        start_utc = dt_util.as_utc(start_local)
        end_utc = dt_util.as_utc(now)

        def _query():
            with session_scope(hass=self.hass, read_only=True) as session:
                return history.get_significant_states_with_session(
                    self.hass, session, start_utc, end_utc, entity_ids, None,
                    True, False, False, True,
                )

        try:
            raw = await get_instance(self.hass).async_add_executor_job(_query)
            result: dict[str, dict[str, Any]] = {}
            total_rows = 0
            for entity_id in entity_ids:
                raw_states = list((raw or {}).get(entity_id, []) or [])
                total_rows += len(raw_states)
                normalized: list[tuple[datetime, str]] = []
                ignored = 0
                device = entity_devices.get(entity_id) or {}
                profile = get_device_profile(device.get("device_profile")) or {}
                state_normalization = dict(profile.get("state_normalization") or {})
                compressor_state_map = dict(state_normalization.get("compressor_state") or {})
                for state in raw_states:
                    value = self._normalize_compressor_state(getattr(state, "state", None), compressor_state_map)
                    if entity_id in heating_entities:
                        raw_value = str(getattr(state, "state", "")).lower()
                        value = raw_value if raw_value in {"on", "off"} else None
                    changed = getattr(state, "last_changed", None) or getattr(state, "last_updated", None)
                    if changed is None:
                        ignored += 1
                        continue
                    stamp = dt_util.as_utc(changed)
                    # Preserve unavailable/unknown as a break in evidence. A
                    # later ON is not proof the compressor stayed ON across it.
                    if value is None:
                        ignored += 1
                        value = "unknown"
                    if normalized and normalized[-1][1] == value:
                        continue
                    normalized.append((stamp, value))

                transitions: list[tuple[datetime, str]] = []
                previous = None
                active_start: datetime | None = None
                last_observed_stop: datetime | None = None
                completed_runs: list[tuple[datetime, datetime, float]] = []
                left_censored_runs: list[tuple[datetime, datetime, float]] = []
                active_start_left_censored = False
                observed_off_intervals: list[tuple[datetime, datetime, float]] = []
                for stamp, value in normalized:
                    if previous is None:
                        # The first Recorder row establishes state at the query
                        # boundary. It is not evidence of an observed start or
                        # a known OFF interval beginning at the query boundary.
                        previous = value
                        if value == "on":
                            # A carried ON state at the query boundary is
                            # observed runtime, but NOT an observed start.
                            active_start = stamp
                            active_start_left_censored = True
                        continue
                    if value == previous:
                        continue
                    if value == "unknown" or previous == "unknown":
                        active_start = None
                        active_start_left_censored = False
                        last_observed_stop = None
                        previous = value
                        continue
                    transitions.append((stamp, value))
                    if value == "on":
                        if last_observed_stop is not None and stamp > last_observed_stop:
                            observed_off_intervals.append(
                                (last_observed_stop, stamp, (stamp - last_observed_stop).total_seconds() / 60.0)
                            )
                        active_start = stamp
                        active_start_left_censored = False
                    elif value == "off":
                        if active_start is not None and stamp > active_start:
                            run = (active_start, stamp, (stamp - active_start).total_seconds() / 60.0)
                            if active_start_left_censored:
                                left_censored_runs.append(run)
                            else:
                                completed_runs.append(run)
                        active_start = None
                        active_start_left_censored = False
                        last_observed_stop = stamp
                    previous = value

                today_start_utc = dt_util.as_utc(today_start)
                # Integrate only observed ON intervals, stopping at unknown /
                # unavailable. Clamp to the actual query time (never +1 min).
                runtime_today_seconds = 0.0
                observed_today_seconds = 0.0
                today_state_intervals = []
                if normalized:
                    first = min(normalized[0][0], end_utc)
                    if first > today_start_utc:
                        today_state_intervals.append({
                            "start": today_start_utc.isoformat(), "end": first.isoformat(),
                            "state": "unknown",
                        })
                    for index, (stamp, value) in enumerate(normalized):
                        next_stamp = normalized[index + 1][0] if index + 1 < len(normalized) else end_utc
                        left = max(stamp, today_start_utc)
                        right = min(next_stamp, end_utc)
                        seconds = max(0.0, (right - left).total_seconds())
                        if seconds:
                            today_state_intervals.append({
                                "start": left.isoformat(), "end": right.isoformat(), "state": value,
                            })
                        if value in {"on", "off"}:
                            observed_today_seconds += seconds
                        if value == "on":
                            runtime_today_seconds += seconds
                # A first row after midnight leaves the earlier interval unknown.
                runtime_today_minutes = round(runtime_today_seconds / 60.0, 1) if normalized else None
                runtime_today_coverage = round(observed_today_seconds / max(1.0, (end_utc - today_start_utc).total_seconds()), 4)
                starts_today = sum(1 for stamp, value in transitions if value == "on" and stamp >= today_start_utc)
                stops_today = sum(1 for stamp, value in transitions if value == "off" and stamp >= today_start_utc)
                completed_today = [run for run in completed_runs if run[1] >= today_start_utc]
                durations = [run[2] for run in completed_runs if run[2] >= 0]
                off_intervals = [interval[2] for interval in observed_off_intervals if interval[2] >= 0]

                # Self-relative cycle profile. Tukey's lower fence identifies
                # statistically unusual short runtimes relative to this Heat
                # Pump's own observed distribution. It is not a manufacturer
                # short-cycle threshold or equipment-health diagnosis.
                median_runtime = round(statistics.median(durations), 1) if durations else None
                q1_runtime = None
                q3_runtime = None
                iqr_runtime = None
                lower_fence_runtime = None
                short_runtime_outliers: list[float] = []
                if len(durations) >= 4:
                    quartiles = statistics.quantiles(durations, n=4, method="inclusive")
                    q1_runtime = round(quartiles[0], 1)
                    q3_runtime = round(quartiles[2], 1)
                    iqr_runtime = round(quartiles[2] - quartiles[0], 1)
                    lower_fence_raw = quartiles[0] - (1.5 * (quartiles[2] - quartiles[0]))
                    lower_fence_runtime = round(max(0.0, lower_fence_raw), 1)
                    short_runtime_outliers = [duration for duration in durations if duration < lower_fence_raw]

                if len(durations) >= 8 and lower_fence_runtime is not None:
                    cycle_profile_evidence = "Ready"
                    cycle_profile_confidence = "High" if len(durations) >= 12 else "Medium"
                    if short_runtime_outliers:
                        cycle_profile_status = "Short-runtime outliers observed"
                        cycle_profile_reason = (
                            f"{len(short_runtime_outliers)} of {len(durations)} completed runs fall below the self-relative "
                            f"Tukey lower fence ({lower_fence_runtime:.1f} min). This is a statistical evidence flag, not a fault diagnosis."
                        )
                    else:
                        cycle_profile_status = "No runtime outliers"
                        cycle_profile_reason = (
                            f"None of {len(durations)} completed runs fall below the self-relative Tukey lower fence "
                            f"({lower_fence_runtime:.1f} min). No manufacturer short-cycle threshold is applied."
                        )
                elif len(durations) >= 4:
                    cycle_profile_evidence = "Building baseline"
                    cycle_profile_confidence = "Limited"
                    cycle_profile_status = "Baseline building"
                    cycle_profile_reason = (
                        f"{len(durations)} completed runs define an initial runtime distribution, but Zeus waits for at least 8 "
                        "completed observed runs before applying self-relative outlier analysis."
                    )
                else:
                    cycle_profile_evidence = "Insufficient"
                    cycle_profile_confidence = "Unavailable"
                    cycle_profile_status = "Insufficient evidence"
                    cycle_profile_reason = "At least 4 completed observed runs are required to establish a self-relative runtime distribution."

                # Restart-interval profile. Only fully observed OFF -> ON gaps
                # are used; an OFF state already present at the Recorder query
                # boundary is never treated as a known interval start.
                median_off_interval = round(statistics.median(off_intervals), 1) if off_intervals else None
                off_q1 = None
                off_q3 = None
                off_iqr = None
                rapid_restart_lower_fence = None
                rapid_restart_outliers: list[float] = []
                if len(off_intervals) >= 4:
                    off_quartiles = statistics.quantiles(off_intervals, n=4, method="inclusive")
                    off_q1 = round(off_quartiles[0], 1)
                    off_q3 = round(off_quartiles[2], 1)
                    off_iqr = round(off_quartiles[2] - off_quartiles[0], 1)
                    rapid_restart_lower_fence_raw = off_quartiles[0] - (1.5 * (off_quartiles[2] - off_quartiles[0]))
                    rapid_restart_lower_fence = round(max(0.0, rapid_restart_lower_fence_raw), 1)
                    rapid_restart_outliers = [interval for interval in off_intervals if interval < rapid_restart_lower_fence_raw]

                if len(off_intervals) >= 8 and rapid_restart_lower_fence is not None:
                    restart_profile_evidence = "Ready"
                    restart_profile_confidence = "High" if len(off_intervals) >= 12 else "Medium"
                    if rapid_restart_outliers:
                        restart_profile_status = "Rapid-restart outliers observed"
                        restart_profile_reason = (
                            f"{len(rapid_restart_outliers)} of {len(off_intervals)} fully observed OFF-to-ON intervals fall below the "
                            f"self-relative Tukey lower fence ({rapid_restart_lower_fence:.1f} min). This is a statistical evidence flag, not a fault diagnosis."
                        )
                    else:
                        restart_profile_status = "No restart outliers"
                        restart_profile_reason = (
                            f"None of {len(off_intervals)} fully observed OFF-to-ON intervals fall below the self-relative Tukey lower fence "
                            f"({rapid_restart_lower_fence:.1f} min). No manufacturer minimum-off-time threshold is applied."
                        )
                elif len(off_intervals) >= 4:
                    restart_profile_evidence = "Building baseline"
                    restart_profile_confidence = "Limited"
                    restart_profile_status = "Baseline building"
                    restart_profile_reason = (
                        f"{len(off_intervals)} fully observed OFF-to-ON intervals define an initial restart distribution, but Zeus waits for at least 8 "
                        "intervals before applying self-relative outlier analysis."
                    )
                else:
                    restart_profile_evidence = "Insufficient"
                    restart_profile_confidence = "Unavailable"
                    restart_profile_status = "Insufficient evidence"
                    restart_profile_reason = "At least 4 fully observed OFF-to-ON intervals are required to establish a self-relative restart distribution."

                if cycle_profile_evidence == "Ready" and restart_profile_evidence == "Ready":
                    cycle_pattern_confidence = "High" if cycle_profile_confidence == "High" and restart_profile_confidence == "High" else "Medium"
                    if short_runtime_outliers and rapid_restart_outliers:
                        cycle_pattern_status = "Combined cycle outliers observed"
                        cycle_pattern_reason = (
                            f"Recorder history contains both {len(short_runtime_outliers)} short-runtime outlier(s) and "
                            f"{len(rapid_restart_outliers)} rapid-restart outlier(s) relative to this Heat Pump's own 7-day distributions. "
                            "Zeus is flagging a pattern for review, not diagnosing equipment short cycling."
                        )
                    elif short_runtime_outliers:
                        cycle_pattern_status = "Short-run outliers observed"
                        cycle_pattern_reason = (
                            f"Recorder history contains {len(short_runtime_outliers)} self-relative short-runtime outlier(s), while the observed restart-interval "
                            "profile has no rapid-restart outliers. This is pattern evidence only."
                        )
                    elif rapid_restart_outliers:
                        cycle_pattern_status = "Rapid-restart outliers observed"
                        cycle_pattern_reason = (
                            f"Recorder history contains {len(rapid_restart_outliers)} self-relative rapid-restart outlier(s), while the runtime profile has no "
                            "short-runtime outliers. This is pattern evidence only."
                        )
                    else:
                        cycle_pattern_status = "No cycle outliers"
                        cycle_pattern_reason = (
                            f"Across {len(durations)} completed runs and {len(off_intervals)} fully observed restart intervals, neither self-relative lower-fence "
                            "analysis found short-side outliers. This does not assert manufacturer compliance or equipment health."
                        )
                elif cycle_profile_evidence in {"Ready", "Building baseline"} or restart_profile_evidence in {"Ready", "Building baseline"}:
                    cycle_pattern_confidence = "Limited"
                    cycle_pattern_status = "Pattern baseline building"
                    cycle_pattern_reason = "Runtime and restart-interval evidence are not both mature enough for a combined self-relative cycle-pattern verdict."
                else:
                    cycle_pattern_confidence = "Unavailable"
                    cycle_pattern_status = "Insufficient pattern evidence"
                    cycle_pattern_reason = "Recorder history does not yet contain enough completed runs and fully observed restart intervals for combined cycle-pattern analysis."

                current_state = normalized[-1][1] if normalized else None
                last_transition_at = transitions[-1][0] if transitions else None
                last_transition = transitions[-1][1] if transitions else None
                last_start = next((stamp for stamp, value in reversed(transitions) if value == "on"), None)
                last_stop = next((stamp for stamp, value in reversed(transitions) if value == "off"), None)
                current_state_age_min = None
                state_anchor = last_transition_at or (normalized[-1][0] if normalized else None)
                if state_anchor is not None:
                    current_state_age_min = max(0.0, (end_utc - state_anchor).total_seconds() / 60.0)

                result[entity_id] = {
                    "status": "Ready" if normalized and runtime_today_coverage >= 0.999 else ("Partial Recorder history" if normalized else "No usable Recorder states"),
                    "source": "Home Assistant Recorder significant states",
                    "window_days": 7,
                    "raw_state_count": len(raw_states),
                    "normalized_state_count": len(normalized),
                    "ignored_state_count": ignored,
                    "transition_count": len(transitions),
                    "today_transitions": [
                        {"at": stamp.isoformat(), "state": value}
                        for stamp, value in transitions if stamp >= today_start_utc
                    ],
                    "today_state_intervals": today_state_intervals,
                    "starts_today": starts_today,
                    "runtime_today_minutes": runtime_today_minutes,
                    "runtime_today_coverage": runtime_today_coverage,
                    "runtime_today_source": "Home Assistant Recorder significant states",
                    "stops_today": stops_today,
                    "completed_cycles_today": len(completed_today),
                    "completed_cycles_7d": len(completed_runs),
                    "left_censored_runs_7d": len(left_censored_runs),
                    "average_runtime_minutes_7d": round(sum(durations) / len(durations), 1) if durations else None,
                    "shortest_runtime_minutes_7d": round(min(durations), 1) if durations else None,
                    "longest_runtime_minutes_7d": round(max(durations), 1) if durations else None,
                    "median_runtime_minutes_7d": median_runtime,
                    "runtime_q1_minutes_7d": q1_runtime,
                    "runtime_q3_minutes_7d": q3_runtime,
                    "runtime_iqr_minutes_7d": iqr_runtime,
                    "short_runtime_lower_fence_minutes_7d": lower_fence_runtime,
                    "short_runtime_outlier_count_7d": len(short_runtime_outliers),
                    "observed_off_interval_count_7d": len(off_intervals),
                    "median_off_interval_minutes_7d": median_off_interval,
                    "off_interval_q1_minutes_7d": off_q1,
                    "off_interval_q3_minutes_7d": off_q3,
                    "off_interval_iqr_minutes_7d": off_iqr,
                    "rapid_restart_lower_fence_minutes_7d": rapid_restart_lower_fence,
                    "rapid_restart_outlier_count_7d": len(rapid_restart_outliers),
                    "restart_profile_evidence": restart_profile_evidence,
                    "restart_profile_confidence": restart_profile_confidence,
                    "restart_profile_status": restart_profile_status,
                    "restart_profile_reason": restart_profile_reason,
                    "cycle_pattern_status": cycle_pattern_status,
                    "cycle_pattern_confidence": cycle_pattern_confidence,
                    "cycle_pattern_reason": cycle_pattern_reason,
                    "cycle_profile_evidence": cycle_profile_evidence,
                    "cycle_profile_confidence": cycle_profile_confidence,
                    "cycle_profile_status": cycle_profile_status,
                    "cycle_profile_reason": cycle_profile_reason,
                    "current_recorder_state": current_state,
                    "current_state_age_minutes": round(current_state_age_min, 1) if current_state_age_min is not None else None,
                    "last_transition": last_transition,
                    "last_transition_at": last_transition_at.isoformat() if last_transition_at else None,
                    "last_start_at": last_start.isoformat() if last_start else None,
                    "last_stop_at": last_stop.isoformat() if last_stop else None,
                    "query_start": start_utc.isoformat(),
                    "query_end": end_utc.isoformat(),
                    "diagnostic_policy": "Observed Recorder transitions only; no short-cycle threshold or equipment diagnosis is applied.",
                }
            self._compressor_history = result
            self._compressor_history_status = {
                "status": "Ready",
                "entity_count": len(entity_ids),
                "row_count": total_rows,
                "source": "Home Assistant Recorder significant states",
                "window_days": 7,
            }
        except Exception as err:
            self._compressor_history = {}
            self._compressor_history_status = {
                "status": "Recorder compressor history unavailable",
                "entity_count": len(entity_ids),
                "row_count": 0,
                "error": f"{type(err).__name__}: {err}",
            }

    @staticmethod
    def _num_stat(value: Any) -> float | None:
        return finite_number(value)

    @staticmethod
    def _statistics_start_datetime(value: Any) -> datetime | None:
        if isinstance(value, datetime):
            stamp = value
        elif isinstance(value, str):
            try:
                stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
        else:
            try:
                numeric = float(value)
                if numeric > 10_000_000_000:
                    numeric /= 1000.0
                stamp = datetime.fromtimestamp(numeric, tz=timezone.utc)
            except (TypeError, ValueError, OSError):
                return None
        return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)

    def _recorder_periods(self, device: dict[str, Any], today: str) -> dict[str, Any] | None:
        entity_id = str(device.get("energy_entity") or "")
        rows = self._recorder_days.get(entity_id)
        if not rows:
            return None
        today_date = datetime.fromisoformat(today).date()
        values = {"today": 0.0, "week": 0.0, "month": 0.0, "year": 0.0, "tracked": 0.0}
        available = set()
        for day, energy in rows.items():
            try:
                day_date = datetime.fromisoformat(day).date()
            except (TypeError, ValueError):
                continue
            value = finite_number(energy)
            if value is None or value < 0 or not date_in_period(day_date, "total", today_date):
                continue
            available.add("total")
            values["tracked"] += value
            if day == today:
                values["today"] = value
                available.add("today")
            if date_in_period(day_date, "week", today_date):
                values["week"] += value
                available.add("week")
            if date_in_period(day_date, "month", today_date):
                values["month"] += value
                available.add("month")
            if date_in_period(day_date, "year", today_date):
                values["year"] += value
                available.add("year")
        return {**values, "available": sorted(available)}

    @staticmethod
    def _row_energy(row: dict[str, Any]) -> float:
        return max(float(row.get("energy_kwh", row.get("integrated_energy_kwh", 0)) or 0), 0.0)

    @staticmethod
    def _row_runtime(row: dict[str, Any]) -> float:
        return max(float(row.get("runtime_minutes", 0) or 0), 0.0)

    def _period_totals(self, device_id: str, today: str) -> dict[str, float | int]:
        days = self.data_lake.data.get("device_daily_summaries", {})
        today_date = datetime.fromisoformat(today).date()
        week_energy = month_energy = year_energy = tracked_energy = 0.0
        week_runtime = month_runtime = year_runtime = tracked_runtime = 0.0
        tracked_days = 0
        today_stored = 0.0
        for day, devices in days.items():
            row = devices.get(device_id)
            if not isinstance(row, dict):
                continue
            try:
                day_date = datetime.fromisoformat(day).date()
            except (TypeError, ValueError):
                continue
            if not date_in_period(day_date, "total", today_date):
                continue
            energy = self._row_energy(row)
            runtime = self._row_runtime(row)
            tracked_energy += energy
            tracked_runtime += runtime
            tracked_days += 1
            if day == today:
                today_stored = energy
            if date_in_period(day_date, "week", today_date):
                week_energy += energy
                week_runtime += runtime
            if day_date is not None and date_in_period(day_date, "month", today_date):
                month_energy += energy
                month_runtime += runtime
            if day_date is not None and date_in_period(day_date, "year", today_date):
                year_energy += energy
                year_runtime += runtime
        return {
            "week_energy": week_energy,
            "month_energy": month_energy,
            "year_energy": year_energy,
            "tracked_energy": tracked_energy,
            "week_runtime": week_runtime,
            "month_runtime": month_runtime,
            "year_runtime": year_runtime,
            "tracked_runtime": tracked_runtime,
            "tracked_days": tracked_days,
            "today_stored": today_stored,
        }

    @staticmethod
    def _entity_state_summary(hass, entity_id: str | None) -> dict[str, Any]:
        if not entity_id:
            return {"mapped": False, "entity_id": None, "available": False, "state": None, "unit": None}
        state = hass.states.get(entity_id)
        raw = str(state.state) if state is not None else None
        available = state is not None and str(raw).lower() not in {"unknown", "unavailable", "none", ""}
        return {
            "mapped": True,
            "entity_id": entity_id,
            "available": available,
            "state": raw if available else None,
            "unit": str(state.attributes.get("unit_of_measurement") or "") if state is not None else None,
        }

    def _evidence_source_diagnostics(self, device: dict[str, Any], historical: dict[str, Any] | None = None) -> dict[str, Any]:
        """Trace canonical device-profile evidence without inventing a profile."""
        device_id = str(device.get("id") or "")
        power_entity = str(device.get("power_entity") or "") or None
        energy_entity = str(device.get("energy_entity") or "") or None
        state_entity = str(device.get("state_entity") or "") or None

        power_state = self._entity_state_summary(self.hass, power_entity)
        energy_state = self._entity_state_summary(self.hass, energy_entity)
        state_state = self._entity_state_summary(self.hass, state_entity)

        recorder_rows = len(self._recorder_days.get(str(energy_entity or ""), {}) or {})
        days = self.data_lake.data.get("device_daily_summaries", {}) or {}
        lake_rows = []
        energy_days = runtime_days = combined_days = sample_days = 0
        total_samples = 0
        for day, device_rows in days.items():
            row = (device_rows or {}).get(device_id) if isinstance(device_rows, dict) else None
            if not isinstance(row, dict):
                continue
            energy = self._row_energy(row)
            runtime = self._row_runtime(row)
            samples = int(row.get("sample_count", 0) or 0)
            lake_rows.append(row)
            if energy > 0.001:
                energy_days += 1
            if runtime > 0:
                runtime_days += 1
            if energy >= 0.03 and runtime >= 15:
                combined_days += 1
            if samples > 0:
                sample_days += 1
                total_samples += samples

        reasons = []
        if not power_entity:
            reasons.append("no mapped power_entity")
        elif not power_state["available"]:
            reasons.append("mapped power_entity is unavailable")
        if not energy_entity:
            reasons.append("no mapped energy_entity")
        elif not energy_state["available"]:
            reasons.append("mapped energy_entity is unavailable")
        if energy_entity and recorder_rows == 0:
            reasons.append("no usable Home Assistant Recorder daily energy statistics")
        if energy_days == 0:
            reasons.append("Data Lake has no positive device-energy day")
        if runtime_days == 0:
            reasons.append("Data Lake has no runtime day")
        if combined_days == 0:
            reasons.append("no Data Lake day contains both qualifying energy and runtime evidence")

        source_status = "usable"
        if combined_days == 0:
            source_status = "no_combined_profile_evidence"
        elif historical and historical.get("quantification_supported") is not True:
            source_status = "collecting_or_variable"
        elif historical and historical.get("quantification_supported") is True:
            source_status = "qualified"

        return {
            "status": source_status,
            "power": power_state,
            "energy": energy_state,
            "state": state_state,
            "recorder_energy_day_count": recorder_rows,
            "data_lake_device_day_count": len(lake_rows),
            "data_lake_energy_day_count": energy_days,
            "data_lake_runtime_day_count": runtime_days,
            "data_lake_combined_profile_day_count": combined_days,
            "data_lake_sample_day_count": sample_days,
            "data_lake_sample_count": total_samples,
            "blocking_reasons": reasons,
            "source_policy": "Registered mappings + Home Assistant state/Recorder + canonical Data Lake device summaries only.",
        }

    def _historical_planning_profile(self, device_id: str) -> dict[str, Any]:
        """Build a conservative typical active-day profile from aligned canonical evidence.

        Energy prefers Home Assistant Recorder daily statistics for the device's
        mapped energy entity. Runtime comes from Zeus's canonical Data Lake
        device daily summary. Evidence is combined only when both values belong
        to the exact same local calendar date. No cross-day matching, synthetic
        runtime, theoretical energy, or fallback arithmetic is allowed.
        """
        device = next(
            (d for d in self.registry.data.get("devices", []) if str(d.get("id") or "") == str(device_id)),
            None,
        ) or {}
        energy_entity = str(device.get("energy_entity") or "")
        recorder_energy_days = self._recorder_days.get(energy_entity, {}) if energy_entity else {}
        lake_days = self.data_lake.data.get("device_daily_summaries", {}) or {}

        observations = []
        aligned_recorder_days = 0
        aligned_datalake_days = 0

        for day, device_rows in lake_days.items():
            row = (device_rows or {}).get(device_id) if isinstance(device_rows, dict) else None
            if not isinstance(row, dict):
                continue

            runtime = self._row_runtime(row)
            samples = int(row.get("sample_count", 0) or 0)
            if runtime < 15:
                continue

            recorder_value = recorder_energy_days.get(str(day))
            if recorder_value is not None:
                try:
                    energy = max(float(recorder_value), 0.0)
                except (TypeError, ValueError):
                    energy = 0.0
                energy_source = "ha_recorder_daily_statistics"
                if energy >= 0.03:
                    aligned_recorder_days += 1
            else:
                # Preserve existing canonical Data Lake evidence as a fallback
                # only when Recorder has no row for this exact date.
                energy = self._row_energy(row)
                energy_source = "data_lake_device_daily_summary"
                if energy >= 0.03:
                    aligned_datalake_days += 1

            if energy < 0.03:
                continue
            avg_power = energy * 60000.0 / runtime
            if avg_power < 30 or avg_power > 50000:
                continue

            observations.append({
                "day": str(day),
                "energy_kwh": energy,
                "runtime_minutes": runtime,
                "average_power_w": avg_power,
                "sample_count": samples,
                "energy_source": energy_source,
            })

        observations.sort(key=lambda x: x["day"])
        recent = observations[-60:]
        count = len(recent)

        if not recent:
            return {
                "status": "insufficient_evidence",
                "quantification_supported": False,
                "active_days": 0,
                "profile_window_days": 60,
                "maturity_percent": 0,
                "active_day_frequency_percent": 0.0,
                "aligned_recorder_runtime_days": 0,
                "aligned_datalake_runtime_days": 0,
                "source": "Device Analytics · Recorder energy + Data Lake runtime · local-day aligned",
                "method": "Same-local-calendar-day alignment only.",
                "missing_evidence": ["at least 5 active historical days with aligned canonical energy and runtime"],
            }

        energies = [x["energy_kwh"] for x in recent]
        runtimes = [x["runtime_minutes"] for x in recent]
        powers = [x["average_power_w"] for x in recent]
        median_energy = statistics.median(energies)
        median_runtime = statistics.median(runtimes)
        median_power = statistics.median(powers)

        def robust_relative_spread(values, center):
            if not values or center <= 0:
                return 1.0
            deviations = [abs(v - center) for v in values]
            return statistics.median(deviations) / center

        energy_spread = robust_relative_spread(energies, median_energy)
        runtime_spread = robust_relative_spread(runtimes, median_runtime)
        power_spread = robust_relative_spread(powers, median_power)
        total_samples = sum(x["sample_count"] for x in recent)

        enough_days = count >= 5
        stable_profile = energy_spread <= 0.60 and runtime_spread <= 0.60 and power_spread <= 0.60
        supported = bool(
            enough_days and stable_profile
            and median_energy > 0 and median_runtime >= 15 and median_power >= 30
        )

        confidence = 0
        if count:
            maturity = min(40.0, count * 5.0)
            stability = max(
                0.0,
                45.0 * (1.0 - min(1.0, max(energy_spread, runtime_spread, power_spread))),
            )
            sampling = min(15.0, total_samples / 100.0)
            confidence = int(max(35, min(92, round(maturity + stability + sampling))))

        missing = []
        if not enough_days:
            missing.append(f"5 active historical days required; {count} aligned days available")
        if enough_days and not stable_profile:
            missing.append("historical active-day energy/runtime/power profile is too variable for safe quantification")

        source_counts = {
            "ha_recorder_daily_statistics": sum(1 for x in recent if x["energy_source"] == "ha_recorder_daily_statistics"),
            "data_lake_device_daily_summary": sum(1 for x in recent if x["energy_source"] == "data_lake_device_daily_summary"),
        }

        # Evidence maturity reports quantity only; profile stability remains a
        # separate mandatory qualification gate.
        maturity_percent = int(max(0, min(100, round(count / 5.0 * 100.0))))
        observed_days = sorted({
            str(day) for day, rows in lake_days.items()
            if isinstance(rows, dict) and isinstance(rows.get(device_id), dict)
        })[-60:]
        active_day_frequency = (count / len(observed_days) * 100.0) if observed_days else 0.0

        return {
            "status": "supported" if supported else "insufficient_evidence",
            "quantification_supported": supported,
            "active_days": count,
            "profile_window_days": 60,
            "maturity_percent": maturity_percent,
            "active_day_frequency_percent": round(active_day_frequency, 1),
            "aligned_recorder_runtime_days": source_counts["ha_recorder_daily_statistics"],
            "aligned_datalake_runtime_days": source_counts["data_lake_device_daily_summary"],
            "typical_energy_kwh": round(median_energy, 3),
            "typical_runtime_minutes": round(median_runtime, 1),
            "typical_power_w": round(median_power, 1),
            "energy_relative_spread": round(energy_spread, 3),
            "runtime_relative_spread": round(runtime_spread, 3),
            "power_relative_spread": round(power_spread, 3),
            "confidence_percent": confidence,
            "source": "Device Analytics · Recorder energy + Data Lake runtime · local-day aligned",
            "source_counts": source_counts,
            "method": "Median active-day profile using exact local-day alignment of canonical Recorder energy and Data Lake runtime; Data Lake energy is used only when Recorder has no row for that same date.",
            "missing_evidence": missing,
        }

    def refresh(self) -> dict[str, Any]:
        today = dt_util.now().date().isoformat()
        stored_today = self.data_lake.data.get("device_daily_summaries", {}).get(today, {})
        devices = []
        total_energy = 0.0
        total_runtime = 0.0
        for device in self.registry.data.get("devices", []):
            if not is_consuming_load(device):
                continue
            device_id = str(device.get("id") or "unknown")
            row = stored_today.get(device_id, {})
            integrated_energy = round(float(row.get("integrated_energy_kwh", row.get("energy_kwh", 0)) or 0), 3)
            measured_energy, measured_method = self._measured_today_energy(device)
            if str(device.get("energy_type")) == "total_increasing" and row.get("energy_method") == "measured_total_increasing_delta":
                measured_energy = float(row.get("energy_kwh", 0) or 0)
                measured_method = "measured_total_increasing_delta"
            if measured_energy is not None:
                energy = round(measured_energy, 3)
                energy_method = measured_method
            else:
                energy = integrated_energy
                energy_method = "power_integration"
            runtime = round(float(row.get("runtime_minutes", 0) or 0), 1)
            period = self._period_totals(device_id, today)
            recorder = self._recorder_periods(device, today)
            available_periods = set(recorder["available"]) if recorder is not None else set()
            if measured_energy is not None and measured_method != "measured_total_increasing_delta":
                available_periods.add("today")
            if recorder is not None:
                if "today" in recorder["available"]:
                    energy = round(recorder["today"], 3)
                    energy_method = "ha_recorder_daily_statistics"
                elif measured_energy is not None:
                    # Add a separately measured live day only when Recorder has
                    # no bucket for it. Do not overwrite a measured zero.
                    for name in ("week", "month", "year", "tracked"):
                        recorder[name] += energy
                week_energy = recorder["week"]
                month_energy = recorder["month"]
                year_energy = recorder["year"]
                tracked_energy = recorder["tracked"]
            else:
                correction = energy - float(period["today_stored"])
                week_energy = max(float(period["week_energy"]) + correction, 0.0)
                month_energy = max(float(period["month_energy"]) + correction, 0.0)
                year_energy = max(float(period["year_energy"]) + correction, 0.0)
                tracked_energy = max(float(period["tracked_energy"]) + correction, 0.0)

            # v14.8.10.2 Martin Heat Pump accounting: split electrical meters
            # are authoritative whenever enabled. Cooling is included only when
            # configured/enabled; thermal channels remain separate evidence.
            hp_split_period_used = False
            if str(device.get("type") or "") == "heat_pump" and bool(device.get("separate_heating_dhw_measurements", False)):
                heating_e = str(device.get("heating_electrical_energy_entity") or "").strip()
                dhw_e = str(device.get("dhw_electrical_energy_entity") or "").strip()
                cooling_e = (str(device.get("cooling_electrical_energy_entity") or "").strip()
                             if bool(device.get("cooling_measurements_enabled", False)) else "")
                hp_entities = [heating_e, dhw_e] + ([cooling_e] if cooling_e else [])
                if heating_e and dhw_e:
                    hp_periods = [self._recorder_periods({"energy_entity": eid}, today) for eid in hp_entities]
                    if all(rowp is not None for rowp in hp_periods):
                        available_periods = set.intersection(*(set(rowp["available"]) for rowp in hp_periods))
                        energy = round(sum(rowp["today"] for rowp in hp_periods), 3)
                        week_energy = sum(rowp["week"] for rowp in hp_periods)
                        month_energy = sum(rowp["month"] for rowp in hp_periods)
                        year_energy = sum(rowp["year"] for rowp in hp_periods)
                        tracked_energy = sum(rowp["tracked"] for rowp in hp_periods)
                        energy_method = "ha_recorder_hp_split_electrical_statistics"
                        hp_split_period_used = True

            lifetime_total = (
                None if hp_split_period_used or trusted_data_epoch() is not None
                else self._lifetime_total_energy(device)
            )
            total_display = lifetime_total if lifetime_total is not None else tracked_energy
            if lifetime_total is not None:
                available_periods.add("total")
            total_method = "meter_lifetime_total" if lifetime_total is not None else "zeus_tracked_total"
            total_energy += energy
            total_runtime += runtime
            historical_profile = self._historical_planning_profile(device_id)
            source_diagnostics = self._evidence_source_diagnostics(device, historical_profile)
            temperature_entity = str(device.get("temperature_entity") or "").strip() or None
            temperature_c = None
            temperature_available = False
            if temperature_entity:
                temp_state = self.hass.states.get(temperature_entity)
                if temp_state and str(temp_state.state).strip().lower() not in {"unknown", "unavailable", "none", ""}:
                    try:
                        temp_value = float(temp_state.state)
                        temp_unit = str(temp_state.attributes.get("unit_of_measurement") or "°C").strip()
                        if temp_unit in {"°F", "F"}:
                            temp_value = (temp_value - 32.0) * 5.0 / 9.0
                        elif temp_unit == "K":
                            temp_value -= 273.15
                        temperature_c = round(temp_value, 1)
                        temperature_available = True
                    except (TypeError, ValueError):
                        pass
            power_entity = str(device.get("power_entity") or "").strip() or None

            def live_electrical_power_w(entity_id: str | None) -> float | None:
                if not entity_id:
                    return None
                power_state = self.hass.states.get(entity_id)
                if power_state is None or str(power_state.state).strip().lower() in {"unknown", "unavailable", "none", ""}:
                    return None
                try:
                    value = max(0.0, float(power_state.state))
                except (TypeError, ValueError):
                    return None
                power_unit = str(power_state.attributes.get("unit_of_measurement") or "W").strip().lower()
                if power_unit in {"kw", "kilowatt", "kilowatts"}: value *= 1000.0
                elif power_unit in {"mw", "megawatt", "megawatts"}: value *= 1000000.0
                elif power_unit not in {"w", "watt", "watts"}: return None
                return value

            primary_power_w = live_electrical_power_w(power_entity)
            current_power_w = float(primary_power_w or 0.0)
            if str(device.get("type") or "") == "heat_pump" and bool(device.get("separate_heating_dhw_measurements", False)):
                heating_power_e = str(device.get("heating_electrical_power_entity") or "").strip()
                dhw_power_e = str(device.get("dhw_electrical_power_entity") or "").strip()
                cooling_power_e = (str(device.get("cooling_electrical_power_entity") or "").strip()
                                   if bool(device.get("cooling_measurements_enabled", False)) else "")
                hp_power_entities = list(dict.fromkeys([heating_power_e, dhw_power_e] + ([cooling_power_e] if cooling_power_e else [])))
                if heating_power_e and dhw_power_e:
                    heating_w = live_electrical_power_w(heating_power_e)
                    dhw_w = live_electrical_power_w(dhw_power_e)
                    cooling_w = live_electrical_power_w(cooling_power_e) if cooling_power_e else None
                    if heating_w is not None and dhw_w is not None and (not cooling_power_e or cooling_w is not None):
                        selected_w, _, _ = choose_circuit_power(heating_w, dhw_w, cooling_w, cooling_power_e)
                        if selected_w is not None:
                            current_power_w = selected_w
            stored_peak_w = max(0.0, float(row.get("peak_power_w", 0) or 0))
            effective_peak_w = max(stored_peak_w, current_power_w)

            cop_entity = str(device.get("cop_entity") or "").strip() or None
            cop_value = None
            cop_available = False
            if cop_entity:
                cop_state = self.hass.states.get(cop_entity)
                if cop_state and str(cop_state.state).strip().lower() not in {"unknown", "unavailable", "none", ""}:
                    try:
                        parsed_cop = float(cop_state.state)
                        if parsed_cop >= 0:
                            cop_value = round(parsed_cop, 2)
                            cop_available = True
                    except (TypeError, ValueError):
                        pass

            heat_pump_inputs = {}
            if str(device.get("type") or "") == "heat_pump":
                for hp_key in (
                    "thermal_power_entity", "thermal_energy_entity",
                    "supply_temperature_entity", "return_temperature_entity",
                    "outdoor_temperature_entity", "compressor_state_entity",
                    "compressor_runtime_entity", "compressor_starts_entity",
                    "dhw_temperature_entity", "dhw_energy_entity",
                    "heating_energy_entity", "cooling_energy_entity",
                    "heating_electrical_power_entity", "heating_thermal_power_entity",
                    "heating_electrical_energy_entity", "heating_thermal_energy_entity",
                    "dhw_electrical_power_entity", "dhw_thermal_power_entity",
                    "dhw_electrical_energy_entity", "dhw_thermal_energy_entity",
                    "cooling_electrical_power_entity", "cooling_electrical_energy_entity",
                    "cooling_thermal_power_entity", "cooling_thermal_energy_entity",
                    "operating_mode_entity", "target_temperature_entity",
                    "jaz_entity",
                    "heat_carrier_forward_entity", "heat_carrier_return_entity",
                    "source_in_temperature_entity", "source_out_temperature_entity",
                    "source_pump_speed_entity", "heat_carrier_pump_speed_entity", "compressor_activity_entity", "heating_active_entity",
                    "compressor_speed_entity", "compressor_target_speed_entity",
                    "dhw_target_temperature_entity",
                ):
                    hp_entity = str(device.get(hp_key) or "").strip()
                    if not hp_entity:
                        continue
                    hp_state = self.hass.states.get(hp_entity)
                    raw_value = hp_state.state if hp_state else None
                    heat_pump_inputs[hp_key] = {
                        "entity_id": hp_entity,
                        "available": bool(hp_state and str(raw_value).strip().lower() not in {"unknown", "unavailable", "none", ""}),
                        "state": raw_value,
                        "unit": hp_state.attributes.get("unit_of_measurement") if hp_state else None,
                        "device_class": hp_state.attributes.get("device_class") if hp_state else None,
                    }

            heat_pump_intelligence = {}
            if str(device.get("type") or "") == "heat_pump":
                def hp_number(key: str) -> float | None:
                    row = heat_pump_inputs.get(key) or {}
                    value = row.get("state")
                    try:
                        number = float(value)
                    except (TypeError, ValueError):
                        return None
                    return number if row.get("available") else None

                def hp_unit(key: str) -> str | None:
                    return (heat_pump_inputs.get(key) or {}).get("unit")

                def delta_pair(a_key: str, b_key: str, *, label: str) -> dict[str, Any]:
                    a = hp_number(a_key)
                    b = hp_number(b_key)
                    ua = hp_unit(a_key)
                    ub = hp_unit(b_key)
                    if a is None or b is None:
                        return {"available": False, "value": None, "unit": ua or ub, "reason": "Both mapped measurements are required."}
                    if ua and ub and ua != ub:
                        return {"available": False, "value": None, "unit": None, "reason": "Mapped measurement units differ; Zeus will not convert implicitly."}
                    delta = a - b
                    # Evidence sanity guard, not a manufacturer performance threshold.
                    # A temperature difference above 40 K/C is far outside the
                    # intended meaning of these paired circuit fields and is more
                    # useful as a mapping-review signal than as fake intelligence.
                    temp_units = {"°c", "c", "°f", "f", "k"}
                    normalized_unit = str(ua or ub or "").strip().lower()
                    if normalized_unit in temp_units and abs(delta) > 40.0:
                        return {
                            "available": False, "value": None, "unit": ua or ub,
                            "reason": f"{label} withheld: mapped values differ by {abs(delta):.1f} {ua or ub}. Review the two source mappings; Zeus does not use implausible circuit deltas as intelligence.",
                            "raw_a": round(a, 3), "raw_b": round(b, 3), "sanity": "mapping_review",
                        }
                    return {"available": True, "value": round(delta, 3), "unit": ua or ub, "reason": "Direct difference of mapped Home Assistant measurements.", "sanity": "accepted"}

                heat_carrier_delta = delta_pair("heat_carrier_forward_entity", "heat_carrier_return_entity", label="Heat-carrier ΔT")
                source_delta = delta_pair("source_in_temperature_entity", "source_out_temperature_entity", label="Source / brine ΔT")
                heating_system_delta = delta_pair("supply_temperature_entity", "return_temperature_entity", label="Heating-system ΔT")
                target_error = delta_pair("supply_temperature_entity", "target_temperature_entity", label="Actual vs target flow")

                thermal_power = hp_number("thermal_power_entity")
                thermal_power_unit = hp_unit("thermal_power_entity")
                electrical_power_w = max(0.0, float(current_power_w or 0.0))
                # v14.8.10.15: when classified Heating/DHW/Cooling electrical
                # power inputs are configured and currently measurable, they are
                # stronger operating-state evidence than residual whole-unit
                # auxiliary power. This keeps Intelligence, Command Center and
                # Timeline aligned: 100 W of pumps/controls with 0 W Heating +
                # 0 W DHW is Standby, not a compressor START. Whole-unit power
                # remains the compatibility fallback when no classified live
                # electrical circuit is available.
                heating_w = live_electrical_power_w(device.get("heating_electrical_power_entity"))
                dhw_w = live_electrical_power_w(device.get("dhw_electrical_power_entity"))
                cooling_eid = (device.get("cooling_electrical_power_entity")
                               if device.get("cooling_measurements_enabled") else None)
                cooling_w = live_electrical_power_w(cooling_eid)
                selected_w, hp_source_policy, hp_mapping_warning = choose_circuit_power(
                    heating_w, dhw_w, cooling_w, cooling_eid)
                if selected_w is not None:
                    electrical_power_w = selected_w
                # Read-only source provenance: do not change power accounting
                # until the split circuit sensors are confirmed independent.
                hp_electrical_power_audit = {
                    "primary_entity": power_entity,
                    "primary_w": round(primary_power_w, 1) if primary_power_w is not None else None,
                    "heating_entity": device.get("heating_electrical_power_entity"),
                    "heating_w": live_electrical_power_w(device.get("heating_electrical_power_entity")),
                    "dhw_entity": device.get("dhw_electrical_power_entity"),
                    "dhw_w": live_electrical_power_w(device.get("dhw_electrical_power_entity")),
                    "cooling_entity": device.get("cooling_electrical_power_entity") if device.get("cooling_measurements_enabled") else None,
                    "cooling_w": live_electrical_power_w(device.get("cooling_electrical_power_entity")) if device.get("cooling_measurements_enabled") else None,
                    "displayed_total_w": round(current_power_w, 1),
                    "cop_denominator_w": round(electrical_power_w, 1),
                    "source_policy": hp_source_policy if selected_w is not None else ("primary" if primary_power_w is not None else "unavailable"),
                    "mapping_warning": hp_mapping_warning,
                    "cooling_whole_system_overlap_suspected": bool(cooling_eid and is_whole_system_meter(cooling_eid)),
                }
                thermal_power_w = None
                thermal_power_source = "unavailable"
                if thermal_power is not None:
                    if str(thermal_power_unit or "") == "kW":
                        thermal_power_w = thermal_power * 1000.0
                    elif str(thermal_power_unit or "") == "W":
                        thermal_power_w = thermal_power
                    if thermal_power_w is not None:
                        thermal_power_source = "mapped_combined_thermal_power"

                # v16.0.266: a split Heating/DHW configuration is a valid
                # alternative to the optional combined thermal-power mapping.
                # Sum only valid measured W/kW channels, never energy counters,
                # and never add these channels to an already mapped whole-unit
                # thermal measurement (which would double count output).
                if thermal_power_w is None and bool(device.get("separate_heating_dhw_measurements", False)):
                    split_thermal_w = []
                    split_missing = []
                    for _key in ("heating_thermal_power_entity", "dhw_thermal_power_entity"):
                        if not str(device.get(_key) or "").strip():
                            continue
                        _value = hp_number(_key)
                        _unit = str(hp_unit(_key) or "").strip()
                        if _value is None or _unit not in ("W", "kW"):
                            split_missing.append(_key)
                            continue
                        split_thermal_w.append(float(_value) * (1000.0 if _unit == "kW" else 1.0))
                    if split_thermal_w and not split_missing:
                        thermal_power_w = sum(split_thermal_w)
                        thermal_power_source = "measured_heating_plus_dhw"
                    elif split_missing:
                        thermal_power_source = "split_thermal_measurement_unavailable"


                derived_live_cop = None
                derived_live_cop_reason = "Mapped thermal power and electrical power are required."
                # v14.8.10-alpha.7: a mapped heat pump that is not consuming
                # meaningful electrical power has no active efficiency ratio.
                # Treat that proven inactive state as COP 0.00 rather than
                # "Unavailable". Unavailable remains reserved for missing or
                # invalid measurement evidence.
                if thermal_power_w is not None and thermal_power_w >= 0.0:
                    if electrical_power_w > 50.0:
                        derived_live_cop = round(thermal_power_w / electrical_power_w, 3)
                        derived_live_cop_reason = "Thermal power ÷ measured electrical power; both are live mapped measurements."
                    else:
                        derived_live_cop = 0.0
                        derived_live_cop_reason = "Mapped electrical and thermal power are available, but the Heat Pump is inactive / below the live COP power floor."

                compressor_state = (heat_pump_inputs.get("compressor_state_entity") or {}).get("state")
                compressor_activity = (heat_pump_inputs.get("compressor_activity_entity") or {}).get("state")
                compressor_speed = hp_number("compressor_speed_entity")
                compressor_speed_unit = hp_unit("compressor_speed_entity")
                compressor_target = hp_number("compressor_target_speed_entity")
                compressor_target_unit = hp_unit("compressor_target_speed_entity")
                operating_mode = (heat_pump_inputs.get("operating_mode_entity") or {}).get("state")

                # Heat Pump Intelligence v2: interpret only evidence Zeus can
                # prove from mapped live measurements and its own Recorder
                # history. Numeric vendor enums require explicit profile maps.
                hp_profile = get_device_profile(device.get("device_profile")) or {}
                state_normalization = dict(hp_profile.get("state_normalization") or {})
                compressor_state_map = dict(state_normalization.get("compressor_state") or {})
                operating_mode_map = dict(state_normalization.get("operating_mode") or {})
                compressor_binary = self._normalize_compressor_state(compressor_state, compressor_state_map)
                compressor_state_raw = None if compressor_state is None else str(compressor_state)
                compressor_state_normalization_reason = (
                    f"Raw compressor state {compressor_state_raw!r} normalized to {compressor_binary.upper()} by canonical/profile mapping."
                    if compressor_binary is not None
                    else (
                        f"Raw numeric compressor state {compressor_state_raw!r} requires an explicit device-profile state map; Zeus will not guess vendor enum semantics."
                        if compressor_state_raw and re.fullmatch(r"[-+]?\d+(?:\.\d+)?", compressor_state_raw.strip())
                        else "Mapped compressor state is not recognized by the manufacturer-independent normalizer."
                    )
                )
                if compressor_binary == "on":
                    interpreted_state = "Running"
                    interpreted_state_reason = "Mapped compressor state reports active operation."
                elif compressor_binary == "off" and electrical_power_w > 0.0:
                    interpreted_state = "Standby"
                    interpreted_state_reason = "Mapped compressor state is off while measured electrical power remains above zero."
                elif compressor_binary == "off":
                    interpreted_state = "Idle"
                    interpreted_state_reason = "Mapped compressor state is off and measured electrical power is zero."
                elif electrical_power_w > 10.0:
                    interpreted_state = "Running"
                    interpreted_state_reason = "Compressor state is not mapped; measured electrical power is used only as fallback activity evidence."
                else:
                    interpreted_state = "Idle"
                    interpreted_state_reason = "No mapped compressor activity is available and measured electrical power is near zero."

                # Confidence for the operating-state conclusion must be
                # established before Observed Activity reuses it for
                # Standby/Idle.  Keep this single source of truth ahead of
                # the activity classifier to avoid initialization-order bugs.
                if compressor_binary is not None and power_entity:
                    state_confidence = "High"
                    state_confidence_reason = "Mapped compressor state and measured electrical power directly support the operating-state conclusion."
                elif compressor_binary is not None:
                    state_confidence = "Medium"
                    state_confidence_reason = "Mapped compressor state supports activity, but electrical power is not mapped for standby confirmation."
                elif power_entity:
                    state_confidence = "Limited"
                    state_confidence_reason = "Operating state uses electrical power fallback because compressor state is unavailable."
                else:
                    state_confidence = "Unavailable"
                    state_confidence_reason = "No authoritative compressor state or electrical-power evidence is mapped."

                mode_text = str(operating_mode or "").strip()
                mode_context, mode_normalization_reason = self._normalize_operating_mode(operating_mode, operating_mode_map)

                # Heat Pump Observed Activity Foundation: classify thermal activity
                # only when independent mapped evidence supports it. Reported mode
                # strings are evidence, not manufacturer-specific commands.
                def hp_activity_label(value: Any) -> str | None:
                    text = str(value or "").strip().lower().replace("_", " ")
                    if not text:
                        return None
                    if any(token in text for token in ("dhw", "domestic hot water", "hot water", "warmwasser")):
                        return "DHW"
                    if any(token in text for token in ("cool", "cooling", "kühlen", "kuehlen")):
                        return "Cooling"
                    if any(token in text for token in ("heat", "heating", "heizen", "heiz")):
                        return "Heating"
                    return None

                activity_from_compressor = hp_activity_label(compressor_activity)
                # A permissive/scheduled operating mode (for example Vitocal
                # "Heizen Kühlen Warmwasser (Zeitprogramm)") describes what the
                # controller may do, not what it is doing now. Never let that
                # multi-mode string falsely prove DHW/Heating/Cooling activity.
                activity_from_mode = None if mode_context in {"Automatic", "Reported mode"} else hp_activity_label(operating_mode)
                # Reuse the already-proven operating interpretation for inactive
                # activity states. This deliberately avoids a second, parallel
                # standby/idle decision path drifting from Intelligence v2.
                if interpreted_state in {"Standby", "Idle"}:
                    observed_activity = interpreted_state
                    observed_activity_confidence = state_confidence
                    observed_activity_source = "Compressor + power" if power_entity else "Compressor state"
                    observed_activity_reason = interpreted_state_reason
                    activity_mode_evidence = "Not active"
                    activity_mode_reason = "Thermal mode is intentionally not inferred while the compressor is stopped."
                elif compressor_binary == "on":
                    if activity_from_compressor and activity_from_mode and activity_from_compressor != activity_from_mode:
                        observed_activity = "Ambiguous"
                        observed_activity_confidence = "Limited"
                        observed_activity_source = "Conflicting mapped modes"
                        observed_activity_reason = "Mapped compressor-activity and operating-mode evidence disagree on the active thermal mode."
                        activity_mode_evidence = "Conflict"
                        activity_mode_reason = f"Compressor activity indicates {activity_from_compressor}; operating mode indicates {activity_from_mode}."
                    else:
                        thermal_activity = activity_from_compressor or activity_from_mode
                        if thermal_activity:
                            observed_activity = thermal_activity
                            observed_activity_confidence = "High" if activity_from_compressor and activity_from_mode else "Medium"
                            observed_activity_source = "Compressor activity + mode" if activity_from_compressor and activity_from_mode else ("Compressor activity" if activity_from_compressor else "Reported mode")
                            observed_activity_reason = f"Active compressor operation is paired with mapped {thermal_activity} mode evidence."
                            activity_mode_evidence = thermal_activity
                            activity_mode_reason = "Mapped active-mode evidence supports the observed thermal activity."
                        else:
                            observed_activity = "Active · mode unknown"
                            observed_activity_confidence = "High"
                            observed_activity_source = "Compressor state"
                            observed_activity_reason = "Mapped compressor state proves active operation, but no mapped evidence identifies Heating, DHW or Cooling."
                            activity_mode_evidence = "Unavailable"
                            activity_mode_reason = "No mapped compressor-activity or operating-mode value identifies a thermal mode."
                elif activity_from_compressor and electrical_power_w > 10.0:
                    observed_activity = activity_from_compressor
                    observed_activity_confidence = "Limited"
                    observed_activity_source = "Activity + power fallback"
                    observed_activity_reason = "Compressor state is unavailable; mapped activity text and measured power provide limited fallback evidence."
                    activity_mode_evidence = activity_from_compressor
                    activity_mode_reason = "Mapped compressor-activity text identifies the thermal mode."
                else:
                    observed_activity = "Unavailable"
                    observed_activity_confidence = "Unavailable"
                    observed_activity_source = "Insufficient evidence"
                    observed_activity_reason = "Mapped evidence is insufficient to classify observed thermal activity safely."
                    activity_mode_evidence = activity_from_mode or "Unavailable"
                    activity_mode_reason = "Reported mode alone is not used to prove active thermal operation."

                available_input_count = sum(1 for item in heat_pump_inputs.values() if item.get("available"))
                has_efficiency_evidence = bool(cop_available or derived_live_cop is not None)

                # Keep the aggregate confidence fields for API compatibility, but
                # Intelligence v2.1 exposes confidence per conclusion. A strong
                # standby conclusion must not imply that COP or mode evidence is
                # equally complete.
                if compressor_binary is not None and power_entity and has_efficiency_evidence:
                    evidence_confidence = "High"
                    confidence_reason = "Compressor state, electrical power and live efficiency evidence are mapped."
                elif compressor_binary is not None and power_entity:
                    evidence_confidence = "Medium"
                    confidence_reason = "Compressor state and electrical power are mapped; live efficiency evidence is incomplete."
                elif power_entity or available_input_count >= 2:
                    evidence_confidence = "Limited"
                    confidence_reason = "Some live Heat Pump evidence is available, but authoritative compressor/power context is incomplete."
                else:
                    evidence_confidence = "Unavailable"
                    confidence_reason = "Insufficient mapped live evidence for Heat Pump interpretation."

                if mode_text:
                    mode_confidence = "High"
                    mode_confidence_reason = "Mode context is reported directly by the mapped Home Assistant operating-mode entity."
                else:
                    mode_confidence = "Unavailable"
                    mode_confidence_reason = "No mapped operating-mode value is available."

                cop_today = ((self._cop_statistics.get(cop_entity) or {}).get("today") or {}) if cop_entity else {}
                cop_today_avg = cop_today.get("average")
                cop_today_buckets = int(cop_today.get("bucket_count") or 0)
                cop_self_delta_pct = None
                cop_self_assessment = "Unavailable"
                cop_self_reason = "A positive direct COP and sufficient active Recorder evidence are required."
                if cop_value is not None and cop_value <= 0:
                    cop_self_assessment = "Inactive"
                    cop_self_reason = "Mapped direct COP is zero/inactive; Zeus does not score efficiency while the Heat Pump is inactive."
                elif cop_value is not None and cop_value > 0 and isinstance(cop_today_avg, (int, float)) and cop_today_avg > 0 and cop_today_buckets >= 2:
                    cop_self_delta_pct = round(((cop_value - float(cop_today_avg)) / float(cop_today_avg)) * 100.0, 1)
                    if cop_self_delta_pct >= 15.0:
                        cop_self_assessment = "Above today average"
                    elif cop_self_delta_pct <= -15.0:
                        cop_self_assessment = "Below own today average"
                    else:
                        cop_self_assessment = "Near own today average"
                    cop_self_reason = "Current direct COP compared only with this Heat Pump's active COP average from today."
                elif cop_value is not None and cop_value > 0:
                    cop_self_assessment = "Collecting evidence"
                    cop_self_reason = "Current COP is valid; more active Recorder buckets are required for self-comparison."

                if cop_value is not None and cop_value <= 0 and compressor_binary == "off":
                    cop_confidence = "High"
                    cop_confidence_reason = "Mapped direct COP and compressor state agree that efficiency scoring is inactive."
                elif cop_value is not None and cop_value <= 0:
                    cop_confidence = "Medium"
                    cop_confidence_reason = "Mapped direct COP is inactive, but compressor evidence does not independently confirm an inactive operating state."
                elif cop_value is not None and cop_value > 0 and cop_today_buckets >= 2:
                    cop_confidence = "High"
                    cop_confidence_reason = "Valid direct COP is supported by sufficient active Recorder evidence for self-comparison."
                elif cop_value is not None and cop_value > 0:
                    cop_confidence = "Medium"
                    cop_confidence_reason = "Current direct COP is valid, but more active Recorder evidence is needed for a strong self-relative conclusion."
                elif derived_live_cop is not None:
                    cop_confidence = "Limited"
                    cop_confidence_reason = "Live COP can be derived from mapped thermal and electrical power, but self-relative scoring still requires direct COP history."
                else:
                    cop_confidence = "Unavailable"
                    cop_confidence_reason = "No valid live COP evidence is available for an efficiency conclusion."

                # Cross-check independent live signals before Zeus presents a
                # strong interpretation. This is intentionally conservative:
                # standby consumption is not a contradiction, and a zero COP
                # immediately after compressor start is treated as transitional
                # rather than a fault.
                evidence_coherence_status = "Unavailable"
                evidence_coherence_reason = "Independent compressor, power and COP evidence is insufficient for a coherence check."
                evidence_coherence_confidence = "Unavailable"
                evidence_coherence_confidence_reason = "No authoritative compressor state is available for cross-checking."
                if compressor_binary == "off":
                    if cop_value is not None and cop_value > 0:
                        evidence_coherence_status = "Conflicting evidence"
                        evidence_coherence_reason = "Compressor state reports off while the mapped direct COP remains positive."
                        evidence_coherence_confidence = "High"
                        evidence_coherence_confidence_reason = "The contradiction is between two directly mapped Home Assistant signals."
                    elif power_entity and cop_value is not None and cop_value <= 0:
                        evidence_coherence_status = "Consistent"
                        evidence_coherence_reason = "Compressor off, measured electrical demand and inactive direct COP agree with an inactive/standby state."
                        evidence_coherence_confidence = "High"
                        evidence_coherence_confidence_reason = "Compressor state, electrical power and direct COP provide independent agreeing evidence."
                    elif power_entity:
                        evidence_coherence_status = "Consistent"
                        evidence_coherence_reason = "Compressor off and measured electrical demand are compatible with idle or standby operation; COP cross-check is unavailable."
                        evidence_coherence_confidence = "Medium"
                        evidence_coherence_confidence_reason = "Two mapped signals agree, but direct COP is unavailable for an independent efficiency cross-check."
                    else:
                        evidence_coherence_status = "Partial"
                        evidence_coherence_reason = "Compressor state is available, but electrical power and COP evidence are incomplete."
                        evidence_coherence_confidence = "Limited"
                        evidence_coherence_confidence_reason = "Only part of the expected independent evidence is mapped."
                elif compressor_binary == "on":
                    if power_entity and electrical_power_w <= 10.0:
                        evidence_coherence_status = "Conflicting evidence"
                        evidence_coherence_reason = "Compressor state reports on while measured electrical power is near zero."
                        evidence_coherence_confidence = "High"
                        evidence_coherence_confidence_reason = "The contradiction is between directly mapped compressor-state and power signals."
                    elif cop_value is not None and cop_value <= 0:
                        evidence_coherence_status = "Transitional"
                        evidence_coherence_reason = "Compressor is running but direct COP is still inactive/zero; Zeus waits for thermal evidence before judging this as a conflict."
                        evidence_coherence_confidence = "Medium"
                        evidence_coherence_confidence_reason = "Compressor activity is authoritative, but COP can lag during startup or thermal measurement transitions."
                    elif power_entity and cop_value is not None and cop_value > 0:
                        evidence_coherence_status = "Consistent"
                        evidence_coherence_reason = "Compressor running, measured electrical demand and positive direct COP agree with active heat-pump operation."
                        evidence_coherence_confidence = "High"
                        evidence_coherence_confidence_reason = "Three independent mapped signals agree on active operation."
                    elif power_entity:
                        evidence_coherence_status = "Partial"
                        evidence_coherence_reason = "Compressor and electrical power support active operation; direct COP cross-check is unavailable."
                        evidence_coherence_confidence = "Medium"
                        evidence_coherence_confidence_reason = "Two mapped operating signals agree, but efficiency evidence is incomplete."
                    else:
                        evidence_coherence_status = "Partial"
                        evidence_coherence_reason = "Compressor reports active operation, but independent electrical-power and COP checks are incomplete."
                        evidence_coherence_confidence = "Limited"
                        evidence_coherence_confidence_reason = "Only part of the expected independent evidence is mapped."

                # Evidence triage converts coherence into a conservative user-facing
                # verdict. This is explicitly about the quality/agreement of mapped
                # evidence, not a diagnosis of Heat Pump hardware health.
                if evidence_coherence_status == "Consistent":
                    evidence_verdict = "No evidence conflict"
                    evidence_verdict_reason = "Independent mapped signals agree with the current operating interpretation; this is an evidence verdict, not an equipment-health diagnosis."
                elif evidence_coherence_status == "Transitional":
                    evidence_verdict = "Observe transition"
                    evidence_verdict_reason = "Mapped signals can legitimately disagree during startup or thermal measurement transitions; Zeus waits for the evidence to settle."
                elif evidence_coherence_status == "Conflicting evidence":
                    evidence_verdict = "Review mapped evidence"
                    evidence_verdict_reason = "Authoritative mapped signals contradict each other. Review the source entities before drawing an equipment conclusion."
                elif evidence_coherence_status == "Partial":
                    evidence_verdict = "Limited evidence"
                    evidence_verdict_reason = "The available mapped signals support only a partial cross-check; Zeus withholds a stronger evidence verdict."
                else:
                    evidence_verdict = "Insufficient evidence"
                    evidence_verdict_reason = "There is not enough independent mapped evidence for a reliable cross-signal verdict."

                compressor_entity = str(device.get("compressor_state_entity") or "").strip()
                cycle_evidence = dict(self._compressor_history.get(compressor_entity) or {}) if compressor_entity else {}
                if not compressor_entity.startswith("binary_sensor.") or compressor_entity == str(device.get("heating_active_entity") or "").strip():
                    cycle_evidence = {"status": "Unverified compressor state", "source": compressor_entity or None}
                device_evidence_key = str(device.get("id") or device.get("name") or "")
                compressor_counter_evidence = dict(self._compressor_counters.get(device_evidence_key) or {})
                compressor_power_evidence = dict(self._compressor_power_evidence.get(device_evidence_key) or {})
                # Preserve independent seven-day binary Recorder evidence even
                # when today's coverage is incomplete. Only daily values may
                # fall back to power inference; never replace the profile.
                binary_today_ready = (str(cycle_evidence.get("status") or "") == "Ready"
                                      and compressor_entity.startswith("binary_sensor.")
                                      and compressor_entity != str(device.get("heating_active_entity") or "").strip())
                # Power clustering alone cannot establish compressor OFF on modulating units.
                # Retain the inference for diagnostics, never publish it as measured cycles.
                power_today_ready = False
                if not cycle_evidence and power_today_ready:
                    cycle_evidence = {
                        "status": "Power fallback only",
                        "source": compressor_power_evidence.get("source"),
                        "cycle_pattern_status": "Insufficient pattern evidence",
                        "cycle_pattern_reason": "No usable binary Recorder profile; power estimates are daily-only.",
                        "cycle_profile_status": "Insufficient evidence",
                        "cycle_profile_reason": "Power estimates do not create a seven-day binary Recorder profile.",
                    }
                daily_cycle_evidence = cycle_evidence if binary_today_ready else (
                    compressor_power_evidence if power_today_ready else {}
                )
                daily_cycle_source = (cycle_evidence.get("source") if binary_today_ready else
                                      compressor_power_evidence.get("source") if power_today_ready else None)
                cycle_evidence_status = str(cycle_evidence.get("status") or "Unavailable")
                if cycle_evidence_status == "Ready":
                    cycle_pattern_status = str(cycle_evidence.get("cycle_pattern_status") or "Insufficient pattern evidence")
                    cycle_pattern_reason = str(cycle_evidence.get("cycle_pattern_reason") or "Combined runtime and restart evidence unavailable.")
                    cycle_profile_status = str(cycle_evidence.get("cycle_profile_status") or "Insufficient evidence")
                    cycle_profile_reason = str(cycle_evidence.get("cycle_profile_reason") or "Self-relative runtime profile unavailable.")
                    if cycle_pattern_status == "No cycle outliers":
                        cycle_analysis_status = "No cycle outliers"
                        cycle_analysis_reason = cycle_pattern_reason
                    elif cycle_pattern_status in {"Combined cycle outliers observed", "Short-run outliers observed", "Rapid-restart outliers observed"}:
                        cycle_analysis_status = "Review cycle outliers"
                        cycle_analysis_reason = cycle_pattern_reason
                    elif cycle_pattern_status == "Pattern baseline building":
                        cycle_analysis_status = "Pattern baseline building"
                        cycle_analysis_reason = cycle_pattern_reason
                    elif cycle_profile_status == "No runtime outliers":
                        cycle_analysis_status = "Restart baseline building"
                        cycle_analysis_reason = "Runtime evidence is mature, but more fully observed OFF-to-ON intervals are required before Zeus makes a combined cycle-pattern conclusion."
                    elif cycle_profile_status == "Short-runtime outliers observed":
                        cycle_analysis_status = "Review runtime outliers"
                        cycle_analysis_reason = cycle_profile_reason
                    else:
                        cycle_analysis_status = "Baseline building"
                        cycle_analysis_reason = cycle_profile_reason
                else:
                    cycle_analysis_status = "Unavailable"
                    cycle_analysis_reason = "Timestamped compressor start/stop transitions are not yet available from Home Assistant Recorder; Zeus does not infer cycles from a live state or cumulative starts counter."

                standby_power_w = round(electrical_power_w, 1) if interpreted_state == "Standby" else None

                heating_history = self._compressor_history.get(str(device.get("heating_active_entity") or "").strip(), {})
                heating_coverage = heating_history.get("runtime_today_coverage") or 0
                heating_summary = {"runtime_minutes": heating_history.get("runtime_today_minutes") if heating_coverage > 0 else None,
                                   "coverage": heating_coverage,
                                   "starts": heating_history.get("starts_today") if heating_coverage > 0 else None,
                                   "stops": heating_history.get("stops_today") if heating_coverage > 0 else None,
                                   "completed_cycles": heating_history.get("stops_today") if heating_coverage > 0 else None,
                                    "fully_observed_cycles": heating_history.get("completed_cycles_today") if heating_coverage > 0 else None,
                                    "cycle_count_basis": "observed_on_to_off_transitions",
                                   "transitions": (heating_history.get("today_transitions") or [])[-40:]}
                heating_statistics = None
                if str(device.get("heating_active_entity") or "").strip():
                    heating_statistics = {"cycle_evidence_status": heating_history.get("status"),
                                          "cycle_starts_today": heating_summary["starts"],
                                          "cycle_stops_today": heating_summary["stops"],
                                          "cycle_completed_today": heating_summary["completed_cycles"],
                                          "cycle_evidence_policy": "Observed space-heating transitions only; not compressor cycles."}
                    for output_key, history_key in [('cycle_today_transitions', 'today_transitions'), ('cycle_completed_7d', 'completed_cycles_7d'), ('cycle_left_censored_runs_7d', 'left_censored_runs_7d'), ('cycle_average_runtime_minutes_7d', 'average_runtime_minutes_7d'), ('cycle_shortest_runtime_minutes_7d', 'shortest_runtime_minutes_7d'), ('cycle_longest_runtime_minutes_7d', 'longest_runtime_minutes_7d'), ('cycle_median_runtime_minutes_7d', 'median_runtime_minutes_7d'), ('cycle_runtime_q1_minutes_7d', 'runtime_q1_minutes_7d'), ('cycle_runtime_q3_minutes_7d', 'runtime_q3_minutes_7d'), ('cycle_runtime_iqr_minutes_7d', 'runtime_iqr_minutes_7d'), ('cycle_short_runtime_lower_fence_minutes_7d', 'short_runtime_lower_fence_minutes_7d'), ('cycle_short_runtime_outlier_count_7d', 'short_runtime_outlier_count_7d'), ('cycle_observed_off_interval_count_7d', 'observed_off_interval_count_7d'), ('cycle_median_off_interval_minutes_7d', 'median_off_interval_minutes_7d'), ('cycle_off_interval_q1_minutes_7d', 'off_interval_q1_minutes_7d'), ('cycle_off_interval_q3_minutes_7d', 'off_interval_q3_minutes_7d'), ('cycle_off_interval_iqr_minutes_7d', 'off_interval_iqr_minutes_7d'), ('cycle_rapid_restart_lower_fence_minutes_7d', 'rapid_restart_lower_fence_minutes_7d'), ('cycle_rapid_restart_outlier_count_7d', 'rapid_restart_outlier_count_7d'), ('cycle_restart_profile_evidence', 'restart_profile_evidence'), ('cycle_restart_profile_confidence', 'restart_profile_confidence'), ('cycle_restart_profile_status', 'restart_profile_status'), ('cycle_restart_profile_reason', 'restart_profile_reason'), ('cycle_pattern_status', 'cycle_pattern_status'), ('cycle_pattern_confidence', 'cycle_pattern_confidence'), ('cycle_pattern_reason', 'cycle_pattern_reason'), ('cycle_profile_evidence', 'cycle_profile_evidence'), ('cycle_profile_confidence', 'cycle_profile_confidence'), ('cycle_profile_status', 'cycle_profile_status'), ('cycle_profile_reason', 'cycle_profile_reason'), ('cycle_current_recorder_state', 'current_recorder_state'), ('cycle_current_state_age_minutes', 'current_state_age_minutes'), ('cycle_last_transition', 'last_transition'), ('cycle_last_transition_at', 'last_transition_at'), ('cycle_last_start_at', 'last_start_at'), ('cycle_last_stop_at', 'last_stop_at'), ('cycle_evidence_policy', 'diagnostic_policy')]:
                        heating_statistics[output_key] = heating_history.get(history_key)
                heat_pump_intelligence = {
                    "heating_statistics": heating_statistics,
                    "heating_history": heating_summary,
                    "status": "Ready" if heat_pump_inputs else "No mapped advanced inputs",
                    "heat_carrier_delta_t": heat_carrier_delta,
                    "source_delta_t": source_delta,
                    "heating_system_delta_t": heating_system_delta,
                    "heating_flow_target_error": target_error,
                    "derived_live_cop": derived_live_cop,
                    "derived_live_cop_reason": derived_live_cop_reason,
                    "thermal_power_w": round(thermal_power_w, 1) if thermal_power_w is not None else None,
                    "thermal_power_source": thermal_power_source,
                    "electrical_power_w": round(electrical_power_w, 1),
                    "electrical_power_source_audit": hp_electrical_power_audit,
                    "compressor_state": compressor_state,
                    "compressor_state_normalized": compressor_binary,
                    "compressor_state_normalization_reason": compressor_state_normalization_reason,
                    "compressor_activity": compressor_activity,
                    "heating_active": (heat_pump_inputs.get("heating_active_entity") or {}).get("state"),
                    "compressor_speed": compressor_speed,
                    "compressor_speed_unit": compressor_speed_unit,
                    "compressor_target_speed": compressor_target,
                    "compressor_target_speed_unit": compressor_target_unit,
                    "operating_mode": operating_mode,
                    "operating_mode_normalized": mode_context,
                    "operating_mode_normalization_reason": mode_normalization_reason,
                    "device_profile": device.get("device_profile"),
                    "state_normalization_profile": hp_profile.get("label") if hp_profile else None,
                    "intelligence_version": 2,
                    "interpreted_operating_state": interpreted_state,
                    "interpreted_operating_state_reason": interpreted_state_reason,
                    "mode_context": mode_context,
                    "evidence_confidence": evidence_confidence,
                    "evidence_confidence_reason": confidence_reason,
                    "state_confidence": state_confidence,
                    "state_confidence_reason": state_confidence_reason,
                    "mode_confidence": mode_confidence,
                    "mode_confidence_reason": mode_confidence_reason,
                    "observed_activity": observed_activity,
                    "observed_activity_confidence": observed_activity_confidence,
                    "observed_activity_reason": observed_activity_reason,
                    "observed_activity_source": observed_activity_source,
                    "observed_activity_mode_evidence": activity_mode_evidence,
                    "observed_activity_mode_evidence_reason": activity_mode_reason,
                    "cop_confidence": cop_confidence,
                    "cop_confidence_reason": cop_confidence_reason,
                    "evidence_coherence_status": evidence_coherence_status,
                    "evidence_coherence_reason": evidence_coherence_reason,
                    "evidence_coherence_confidence": evidence_coherence_confidence,
                    "evidence_coherence_confidence_reason": evidence_coherence_confidence_reason,
                    "evidence_verdict": evidence_verdict,
                    "evidence_verdict_reason": evidence_verdict_reason,
                    "available_input_count": available_input_count,
                    "standby_power_w": standby_power_w,
                    "cop_self_assessment": cop_self_assessment,
                    "cop_self_delta_percent": cop_self_delta_pct,
                    "cop_self_assessment_reason": cop_self_reason,
                    "cycle_analysis_status": cycle_analysis_status,
                    "cycle_analysis_reason": cycle_analysis_reason,
                    "cycle_evidence_status": cycle_evidence_status,
                    "cycle_evidence_source": cycle_evidence.get("source"),
                    "cycle_evidence_window_days": cycle_evidence.get("window_days"),
                    "cycle_raw_state_count": cycle_evidence.get("raw_state_count"),
                    "cycle_transition_count": cycle_evidence.get("transition_count"),
                    "cycle_today_transitions": cycle_evidence.get("today_transitions") or [],
                    "compressor_today_state_intervals": cycle_evidence.get("today_state_intervals") or [],
                    # Prefer the mapped binary compressor-state Recorder timeline.
                    # Power-based inference is retained only as fallback and
                    # separately exposed for diagnostic comparison.
                    "cycle_starts_today": daily_cycle_evidence.get("starts_today") if daily_cycle_evidence else compressor_counter_evidence.get("starts_today"),
                    "compressor_runtime_today_minutes": daily_cycle_evidence.get("runtime_today_minutes") if daily_cycle_evidence.get("runtime_today_minutes") is not None else compressor_counter_evidence.get("runtime_today_minutes"),
                    "compressor_daily_method": "binary_state" if binary_today_ready else "power_inference" if power_today_ready else "counter_or_unavailable",
                    "compressor_daily_entity": compressor_entity if binary_today_ready else compressor_power_evidence.get("source") if power_today_ready else compressor_counter_evidence.get("runtime_entity"),
                    "compressor_daily_coverage": daily_cycle_evidence.get("runtime_today_coverage"),
                    "compressor_daily_threshold_w": daily_cycle_evidence.get("learned_threshold_w"),
                    "compressor_runtime_today_source": daily_cycle_source if daily_cycle_evidence.get("runtime_today_minutes") is not None else compressor_counter_evidence.get("runtime_entity"),
                    "compressor_runtime_power_minutes": compressor_power_evidence.get("runtime_today_minutes") if compressor_power_evidence.get("status") == "Ready" else None,
                    "compressor_runtime_counter_minutes": compressor_counter_evidence.get("runtime_today_minutes"),
                    "compressor_runtime_counter_source": compressor_counter_evidence.get("runtime_entity"),
                    "compressor_runtime_disagreement_minutes": (
                        round(abs(float(compressor_power_evidence["runtime_today_minutes"]) -
                                  float(compressor_counter_evidence["runtime_today_minutes"])), 1)
                        if compressor_power_evidence.get("status") == "Ready"
                        and compressor_power_evidence.get("runtime_today_minutes") is not None
                        and compressor_counter_evidence.get("runtime_today_minutes") is not None else None
                    ),
                    "compressor_starts_today_source": daily_cycle_source or compressor_counter_evidence.get("starts_entity"),
                    "compressor_power_diagnostic": dict(self._compressor_power_debug.get(device_evidence_key) or {}),
                    "cycle_stops_today": daily_cycle_evidence.get("stops_today"),
                    "cycle_completed_today": daily_cycle_evidence.get("completed_cycles_today"),
                    "cycle_completed_7d": cycle_evidence.get("completed_cycles_7d"),
                    "cycle_left_censored_runs_7d": cycle_evidence.get("left_censored_runs_7d"),
                    "cycle_average_runtime_minutes_7d": cycle_evidence.get("average_runtime_minutes_7d"),
                    "cycle_shortest_runtime_minutes_7d": cycle_evidence.get("shortest_runtime_minutes_7d"),
                    "cycle_longest_runtime_minutes_7d": cycle_evidence.get("longest_runtime_minutes_7d"),
                    "cycle_median_runtime_minutes_7d": cycle_evidence.get("median_runtime_minutes_7d"),
                    "cycle_runtime_q1_minutes_7d": cycle_evidence.get("runtime_q1_minutes_7d"),
                    "cycle_runtime_q3_minutes_7d": cycle_evidence.get("runtime_q3_minutes_7d"),
                    "cycle_runtime_iqr_minutes_7d": cycle_evidence.get("runtime_iqr_minutes_7d"),
                    "cycle_short_runtime_lower_fence_minutes_7d": cycle_evidence.get("short_runtime_lower_fence_minutes_7d"),
                    "cycle_short_runtime_outlier_count_7d": cycle_evidence.get("short_runtime_outlier_count_7d"),
                    "cycle_observed_off_interval_count_7d": cycle_evidence.get("observed_off_interval_count_7d"),
                    "cycle_median_off_interval_minutes_7d": cycle_evidence.get("median_off_interval_minutes_7d"),
                    "cycle_off_interval_q1_minutes_7d": cycle_evidence.get("off_interval_q1_minutes_7d"),
                    "cycle_off_interval_q3_minutes_7d": cycle_evidence.get("off_interval_q3_minutes_7d"),
                    "cycle_off_interval_iqr_minutes_7d": cycle_evidence.get("off_interval_iqr_minutes_7d"),
                    "cycle_rapid_restart_lower_fence_minutes_7d": cycle_evidence.get("rapid_restart_lower_fence_minutes_7d"),
                    "cycle_rapid_restart_outlier_count_7d": cycle_evidence.get("rapid_restart_outlier_count_7d"),
                    "cycle_restart_profile_evidence": cycle_evidence.get("restart_profile_evidence"),
                    "cycle_restart_profile_confidence": cycle_evidence.get("restart_profile_confidence"),
                    "cycle_restart_profile_status": cycle_evidence.get("restart_profile_status"),
                    "cycle_restart_profile_reason": cycle_evidence.get("restart_profile_reason"),
                    "cycle_pattern_status": cycle_evidence.get("cycle_pattern_status"),
                    "cycle_pattern_confidence": cycle_evidence.get("cycle_pattern_confidence"),
                    "cycle_pattern_reason": cycle_evidence.get("cycle_pattern_reason"),
                    "cycle_profile_evidence": cycle_evidence.get("cycle_profile_evidence"),
                    "cycle_profile_confidence": cycle_evidence.get("cycle_profile_confidence"),
                    "cycle_profile_status": cycle_evidence.get("cycle_profile_status"),
                    "cycle_profile_reason": cycle_evidence.get("cycle_profile_reason"),
                    "cycle_current_recorder_state": cycle_evidence.get("current_recorder_state"),
                    "cycle_current_state_age_minutes": cycle_evidence.get("current_state_age_minutes"),
                    "cycle_last_transition": cycle_evidence.get("last_transition"),
                    "cycle_last_transition_at": cycle_evidence.get("last_transition_at"),
                    "cycle_last_start_at": cycle_evidence.get("last_start_at"),
                    "cycle_last_stop_at": cycle_evidence.get("last_stop_at"),
                    "cycle_evidence_policy": cycle_evidence.get("diagnostic_policy") or "Observed Recorder transitions only; no short-cycle threshold or equipment diagnosis is applied.",
                    "dhw_temperature": hp_number("dhw_temperature_entity"),
                    "dhw_temperature_unit": hp_unit("dhw_temperature_entity"),
                    "dhw_target_temperature": hp_number("dhw_target_temperature_entity"),
                    "dhw_target_temperature_unit": hp_unit("dhw_target_temperature_entity"),
                    # v14.8.2-alpha.9: expose circuit-group enablement so the frontend can
                    # hide disabled groups instead of rendering misleading Unavailable cards.
                    "separate_heating_dhw_measurements": bool(device.get("separate_heating_dhw_measurements", False)),
                    "cooling_measurements_enabled": bool(device.get("cooling_measurements_enabled", False)),
                    # v14.8.2-alpha.8: keep circuit electrical consumption and thermal generation
                    # as separate evidence channels. These values are never added to the whole-unit
                    # Heat Pump totals, preventing double counting when the primary Power/Energy
                    # mapping already represents the complete appliance.
                    "heating_electrical_power_state": hp_number("heating_electrical_power_entity"),
                    "heating_electrical_power_unit": hp_unit("heating_electrical_power_entity"),
                    "heating_thermal_power_state": hp_number("heating_thermal_power_entity"),
                    "heating_thermal_power_unit": hp_unit("heating_thermal_power_entity"),
                    "heating_electrical_energy_state": hp_number("heating_electrical_energy_entity"),
                    "heating_electrical_energy_unit": hp_unit("heating_electrical_energy_entity"),
                    "heating_thermal_energy_state": hp_number("heating_thermal_energy_entity"),
                    "heating_thermal_energy_unit": hp_unit("heating_thermal_energy_entity"),
                    "dhw_electrical_power_state": hp_number("dhw_electrical_power_entity"),
                    "dhw_electrical_power_unit": hp_unit("dhw_electrical_power_entity"),
                    "dhw_thermal_power_state": hp_number("dhw_thermal_power_entity"),
                    "dhw_thermal_power_unit": hp_unit("dhw_thermal_power_entity"),
                    "dhw_electrical_energy_state": hp_number("dhw_electrical_energy_entity"),
                    "dhw_electrical_energy_unit": hp_unit("dhw_electrical_energy_entity"),
                    "dhw_thermal_energy_state": hp_number("dhw_thermal_energy_entity"),
                    "dhw_thermal_energy_unit": hp_unit("dhw_thermal_energy_entity"),
                    "cooling_electrical_power_state": hp_number("cooling_electrical_power_entity"),
                    "cooling_electrical_power_unit": hp_unit("cooling_electrical_power_entity"),
                    "cooling_electrical_energy_state": hp_number("cooling_electrical_energy_entity"),
                    "cooling_electrical_energy_unit": hp_unit("cooling_electrical_energy_entity"),
                    "cooling_thermal_power_state": hp_number("cooling_thermal_power_entity"),
                    "cooling_thermal_power_unit": hp_unit("cooling_thermal_power_entity"),
                    "cooling_thermal_energy_state": hp_number("cooling_thermal_energy_entity"),
                    "cooling_thermal_energy_unit": hp_unit("cooling_thermal_energy_entity"),
                    # v14.8.2-alpha.13: explicit mapping presence is separate from live
                    # availability. The frontend uses these flags to hide genuinely
                    # unconfigured circuit cards without hiding a configured sensor that
                    # is temporarily unavailable.
                    "heating_electrical_power_configured": bool(str(device.get("heating_electrical_power_entity") or "").strip()),
                    "heating_thermal_power_configured": bool(str(device.get("heating_thermal_power_entity") or "").strip()),
                    "heating_electrical_energy_configured": bool(str(device.get("heating_electrical_energy_entity") or "").strip()),
                    "heating_thermal_energy_configured": bool(str(device.get("heating_thermal_energy_entity") or "").strip()),
                    "dhw_electrical_power_configured": bool(str(device.get("dhw_electrical_power_entity") or "").strip()),
                    "dhw_thermal_power_configured": bool(str(device.get("dhw_thermal_power_entity") or "").strip()),
                    "dhw_electrical_energy_configured": bool(str(device.get("dhw_electrical_energy_entity") or "").strip()),
                    "dhw_thermal_energy_configured": bool(str(device.get("dhw_thermal_energy_entity") or "").strip()),
                    # Legacy/unclassified meters remain visible only as migration evidence.
                    "heating_energy_state": hp_number("heating_energy_entity"),
                    "heating_energy_unit": hp_unit("heating_energy_entity"),
                    "dhw_energy_state": hp_number("dhw_energy_entity"),
                    "dhw_energy_unit": hp_unit("dhw_energy_entity"),
                    "cooling_energy_state": hp_number("cooling_energy_entity"),
                    "cooling_energy_unit": hp_unit("cooling_energy_entity"),
                    "policy": "Measured relationships only. Zeus does not infer manufacturer limits, expected COP, or thermal output when the required measurement is missing.",
                }

            # v14.8.2-alpha.13: derive current-day deltas for the separate HP
            # circuit energy meters. Raw total_increasing states are lifetime counters
            # and must never be shown as Command Center day values. Recorder periods
            # provide the same day semantics used elsewhere in Zeus.
            if heat_pump_intelligence is not None:
                for _prefix, _entity_key in (
                    ("heating_electrical", "heating_electrical_energy_entity"),
                    ("heating_thermal", "heating_thermal_energy_entity"),
                    ("dhw_electrical", "dhw_electrical_energy_entity"),
                    ("dhw_thermal", "dhw_thermal_energy_entity"),
                ):
                    _entity = str(device.get(_entity_key) or "").strip()
                    _period = self._recorder_periods({"energy_entity": _entity}, today) if _entity else None
                    for _period_name in ("today", "week", "month", "year"):
                        heat_pump_intelligence[f"{_prefix}_energy_{_period_name}_kwh"] = (
                            round(float(_period.get(_period_name, 0.0)), 3) if _period is not None else None
                        )
                    heat_pump_intelligence[f"{_prefix}_energy_method"] = (
                        "ha_recorder_statistics_delta" if _period is not None else None
                    )

            # v16.0.434: independent, read-only circuit efficiency diagnostics.
            # Do not modify existing consumption totals or infer heating/DHW splits.
            if heat_pump_intelligence is not None:
                heat_pump_intelligence["circuit_efficiency"] = circuit_efficiency(
                    device, heat_pump_intelligence
                )

            # v16.0.272: ratio-of-energy COP from classified circuit
            # Recorder deltas, never an average of inactive hourly COP=0.
            hp_energy_cop = {}
            if heat_pump_intelligence is not None:
                for _period_name in ("month", "year"):
                    _vals = []
                    for _key in ("heating_electrical", "dhw_electrical",
                                 "heating_thermal", "dhw_thermal"):
                        _value = heat_pump_intelligence.get(f"{_key}_energy_{_period_name}_kwh")
                        _vals.append(_value if isinstance(_value, (int, float))
                                     and math.isfinite(_value) and _value >= 0 else None)
                    if all(v is not None for v in _vals) and (_vals[0] + _vals[1]) > 0:
                        hp_energy_cop[_period_name] = round((_vals[2] + _vals[3]) / (_vals[0] + _vals[1]), 3)
                    else:
                        hp_energy_cop[_period_name] = None
                heat_pump_intelligence["energy_cop_month"] = hp_energy_cop["month"]
                heat_pump_intelligence["energy_cop_year"] = hp_energy_cop["year"]
                heat_pump_intelligence["energy_cop_method"] = "classified_split_recorder_energy_ratio"
                heat_pump_intelligence["energy_cop_warning"] = "Requires complete heating and DHW electrical/thermal period statistics."
            hp_dhw_period = None
            hp_dhw_energy_entity = ""
            if str(device.get("type") or "") == "heat_pump":
                hp_dhw_energy_entity = str(device.get("dhw_thermal_energy_entity") or device.get("dhw_energy_entity") or "").strip()
                if hp_dhw_energy_entity:
                    hp_dhw_period = self._recorder_periods({"energy_entity": hp_dhw_energy_entity}, today)

            devices.append({
                "id": device_id,
                "name": device.get("name") or device_id,
                "type": device.get("type", "custom"),
                "power_entity": device.get("power_entity"),
                "energy_entity": device.get("energy_entity"),
                "energy_type": device.get("energy_type", "auto"),
                "temperature_entity": temperature_entity,
                "temperature_c": temperature_c,
                "temperature_available": temperature_available,
                "cop_entity": cop_entity,
                "cop": cop_value,
                "cop_available": cop_available,
                "cop_method": "direct_home_assistant_sensor" if cop_entity else None,
                "cop_history_method": "ha_recorder_statistics_active_mean" if cop_entity and cop_entity in self._cop_statistics else None,
                "cop_history_status": dict(self._cop_statistics_status) if cop_entity else None,
                "cop_today_average": ((self._cop_statistics.get(cop_entity) or {}).get("today") or {}).get("average") if cop_entity else None,
                "cop_week_average": ((self._cop_statistics.get(cop_entity) or {}).get("week") or {}).get("average") if cop_entity else None,
                "cop_month_energy_ratio": hp_energy_cop.get("month"),
                "cop_year_energy_ratio": hp_energy_cop.get("year"),
                "cop_month_average": ((self._cop_statistics.get(cop_entity) or {}).get("month") or {}).get("average") if cop_entity else None,
                "cop_year_average": ((self._cop_statistics.get(cop_entity) or {}).get("year") or {}).get("average") if cop_entity else None,
                "cop_today_bucket_count": ((self._cop_statistics.get(cop_entity) or {}).get("today") or {}).get("bucket_count") if cop_entity else 0,
                "cop_week_bucket_count": ((self._cop_statistics.get(cop_entity) or {}).get("week") or {}).get("bucket_count") if cop_entity else 0,
                "cop_month_bucket_count": ((self._cop_statistics.get(cop_entity) or {}).get("month") or {}).get("bucket_count") if cop_entity else 0,
                "cop_year_bucket_count": ((self._cop_statistics.get(cop_entity) or {}).get("year") or {}).get("bucket_count") if cop_entity else 0,
                "heat_pump_inputs": heat_pump_inputs,
                "heat_pump_input_count": len(heat_pump_inputs),
                "heat_pump_input_policy": "Optional canonical Home Assistant entity mappings; missing values are never estimated.",
                "heat_pump_intelligence": heat_pump_intelligence,
                "dhw_energy_entity": hp_dhw_energy_entity or None,
                "dhw_energy_method": "ha_recorder_daily_statistics" if hp_dhw_period is not None else None,
                "dhw_energy_today_kwh": round(float(hp_dhw_period.get("today", 0.0)), 3) if hp_dhw_period is not None else None,
                "dhw_energy_week_kwh": round(float(hp_dhw_period.get("week", 0.0)), 3) if hp_dhw_period is not None else None,
                "dhw_energy_month_kwh": round(float(hp_dhw_period.get("month", 0.0)), 3) if hp_dhw_period is not None else None,
                "dhw_energy_year_kwh": round(float(hp_dhw_period.get("year", 0.0)), 3) if hp_dhw_period is not None else None,
                "energy_today_kwh": round(energy, 3),
                "energy_week_kwh": round(week_energy, 3),
                "energy_month_kwh": round(month_energy, 3),
                "energy_year_kwh": round(year_energy, 3),
                "energy_total_kwh": round(total_display, 3),
                "energy_tracked_total_kwh": round(tracked_energy, 3),
                "energy_periods_available": sorted(available_periods),
                "total_method": total_method,
                "tracked_days": int(period["tracked_days"]),
                "runtime_today_minutes": runtime,
                "runtime_week_minutes": round(float(period["week_runtime"]), 1),
                "runtime_month_minutes": round(float(period["month_runtime"]), 1),
                "runtime_year_minutes": round(float(period["year_runtime"]), 1),
                "peak_power_today_w": round(effective_peak_w, 1),
                "peak_power_source": "max(stored_today_peak,current_live_power)",
                "estimated_cost_today": None,
                "sample_count": int(row.get("sample_count", 0) or 0),
                "method": energy_method,
                "integrated_energy_today_kwh": integrated_energy,
                "historical_planning_profile": historical_profile,
                "planning_evidence_sources": source_diagnostics,
            })
        # Read-only experimental evidence: never substitute for existing COP.
        for item in devices:
            if item.get("device_type") == "heat_pump" or item.get("type") == "heat_pump":
                item["total_input_efficiency"] = dict(self._hp_total_input_evidence.get(str(item.get("device_id") or item.get("id") or ""), {}))
        devices.sort(key=lambda d: d["energy_today_kwh"], reverse=True)
        self.last = {
            "status": "Ready" if devices else "Waiting",
            "date": today,
            "device_count": len(devices),
            "total_device_energy_today_kwh": round(total_energy, 3),
            "total_runtime_today_minutes": round(total_runtime, 1),
            "devices": devices,
            "top_device": devices[0] if devices else None,
            "summary": (f"Tracked {len(devices)} devices; {total_energy:.2f} kWh today." if devices else "No enabled registered devices to track."),
            "method_note": "Today, calendar week (Monday-to-today), month and year prefer Home Assistant Recorder statistics for each mapped device energy entity. Total uses the lifetime meter reading when available.",
            "recorder_energy_source": dict(self._recorder_status),
            "heat_pump_total_input_evidence": {key: dict(value) for key, value in self._hp_total_input_evidence.items()},
            "heat_pump_total_input_last_refresh_at": (self._hp_total_input_last_refresh_at.isoformat() if self._hp_total_input_last_refresh_at else None),
            "heat_pump_total_input_last_error": self._hp_total_input_last_error,
            "safety": "Read-only device analytics.",
        }
        self.event_bus.publish("DeviceAnalyticsUpdated", "DeviceAnalyticsEngine", {"device_count": len(devices)})
        return self.last

    def summary(self) -> dict[str, Any]:
        return self.last

    def _normalized_energy_state(self, entity_id: str | None) -> tuple[float | None, Any | None]:
        if not entity_id:
            return None, None
        state = self.hass.states.get(entity_id)
        if state is None or str(state.state).lower() in ("unknown", "unavailable", "none", ""):
            return None, state
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None, state
        unit = str(state.attributes.get("unit_of_measurement") or "").strip().lower()
        if unit in ("wh", "watt-hour", "watt-hours"):
            value /= 1000.0
        elif unit in ("mwh", "megawatt-hour", "megawatt-hours"):
            value *= 1000.0
        elif unit not in ("kwh", "kilowatt-hour", "kilowatt-hours"):
            return None, state
        return max(value, 0.0), state

    def _lifetime_total_energy(self, device: dict[str, Any]) -> float | None:
        value, state = self._normalized_energy_state(device.get("energy_entity"))
        if value is None or state is None:
            return None
        configured_type = str(device.get("energy_type") or "auto")
        state_class = str(state.attributes.get("state_class") or "").lower()
        if configured_type == "total_increasing" or state_class == "total_increasing":
            return value
        return None

    def _measured_today_energy(self, device: dict[str, Any]) -> tuple[float | None, str | None]:
        """Read a mapped daily-energy entity when it already represents today's use."""
        value, state = self._normalized_energy_state(device.get("energy_entity"))
        if value is None or state is None:
            return None, None
        entity_id = str(device.get("energy_entity") or "")
        friendly = str(state.attributes.get("friendly_name") or "").lower()
        identifier = f"{entity_id.lower()} {friendly}"
        state_class = str(state.attributes.get("state_class") or "").lower()
        last_reset = state.attributes.get("last_reset")
        configured_type = str(device.get("energy_type") or "auto")
        if configured_type == "total_increasing":
            return None, None
        daily_hint = configured_type == "daily" or any(token in identifier for token in ("today", "daily", "day_energy", "energy_day", "daily_energy"))
        resetting_total = bool(last_reset)
        if daily_hint or resetting_total or state_class == "measurement":
            return value, "measured_daily_energy"
        return None, None


class DailyBriefingEngine:
    """Create a plain-language daily briefing and comparison cards."""

    def __init__(self, event_bus, analytics, device_analytics, optimizer, forecast) -> None:
        self.event_bus = event_bus
        self.analytics = analytics
        self.device_analytics = device_analytics
        self.optimizer = optimizer
        self.forecast = forecast
        self.last = {"status": "Waiting", "briefing": "Collecting data."}

    @staticmethod
    def _delta_text(label: str, item: dict[str, Any]) -> str:
        diff = float(item.get("difference_kwh", 0) or 0)
        direction = "more" if diff > 0 else "less"
        return f"{label} is {abs(diff):.2f} kWh {direction} than yesterday." if abs(diff) >= 0.01 else f"{label} is similar to yesterday."

    def refresh(self) -> dict[str, Any]:
        history = self.analytics.summary()
        periods = history.get("periods", {})
        today = periods.get("today", {})
        comparison = history.get("comparison", {}).get("today_vs_yesterday", {})
        devices = self.device_analytics.summary()
        recommendation = (self.optimizer.summary().get("recommendations") or [None])[0]
        forecast = self.forecast.summary().get("best_surplus_window")
        top = devices.get("top_device")
        sentences = [
            f"Solar generated {float(today.get('solar_energy_kwh', 0) or 0):.2f} kWh today and the home consumed {float(today.get('house_energy_kwh', 0) or 0):.2f} kWh.",
            f"Grid import is {float(today.get('grid_import_energy_kwh', 0) or 0):.2f} kWh and export is {float(today.get('grid_export_energy_kwh', 0) or 0):.2f} kWh.",
        ]
        if top:
            sentences.append(f"The highest tracked device is {top.get('name')} at {float(top.get('energy_today_kwh', 0) or 0):.2f} kWh.")
        if recommendation:
            sentences.append(str(recommendation.get("reason") or recommendation.get("action") or "A recommendation is available."))
        if forecast:
            sentences.append(f"The best expected surplus window is around {int(forecast.get('hour', 0)):02d}:00.")
        cards = [
            {"key": "solar", "title": "Solar vs yesterday", "text": self._delta_text("Solar generation", comparison.get("solar_energy_kwh", {}))},
            {"key": "consumption", "title": "Consumption vs yesterday", "text": self._delta_text("Consumption", comparison.get("house_energy_kwh", {}))},
            {"key": "grid", "title": "Grid import vs yesterday", "text": self._delta_text("Grid import", comparison.get("grid_import_energy_kwh", {}))},
        ]
        self.last = {
            "status": "Ready" if history.get("status") == "Ready" else "Waiting",
            "briefing": " ".join(sentences),
            "cards": cards,
            "today": today,
            "top_device": top,
            "recommendation": recommendation,
            "best_surplus_window": forecast,
            "summary": "Daily briefing and comparisons are ready.",
            "safety": "Information and recommendations only.",
        }
        self.event_bus.publish("DailyBriefingUpdated", "DailyBriefingEngine", {"status": self.last["status"]})
        return self.last

    def summary(self) -> dict[str, Any]:
        return self.last
