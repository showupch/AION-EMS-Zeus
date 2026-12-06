"""Device Energy Attribution Engine (DEA).

Read-only, time-aligned attribution of registered-device consumption to solar,
battery and grid sources. Device power history determines when consumption
occurred; mapped device energy remains authoritative for period totals.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import asyncio
import logging
import math
from typing import Any

from .device_roles import is_consuming_load
from .measurement_evidence import energy_value
from .period_authority import PeriodWindow, accounting_year_start, canonical_period_window, trusted_data_epoch
from .finance_evidence import device_grid_finance, device_import_pricer, qualified_gross_flows

from homeassistant.util import dt as dt_util
from homeassistant.components.recorder import get_instance, history
from homeassistant.components.recorder.util import session_scope

_LOGGER = logging.getLogger(__name__)


class DeviceEnergyAttributionEngine:
    """Attribute device energy from synchronized Home Assistant statistics."""

    PERIODS = {
        "today": (1, "5minute"),
        "week": (7, "15minute"),
        "month": (32, "15minute"),
        # Year uses the same measured hourly-statistics path as Month. The
        # canonical period authority supplies the trusted accounting boundary
        # (01.09 on installations whose Zeus data epoch starts there).
        "year": (366, "hourly_statistics"),
    }

    def __init__(self, hass, event_bus, registry, device_analytics, finance_analytics=None) -> None:
        self._finance_analytics = finance_analytics
        self.hass = hass
        self.event_bus = event_bus
        self.registry = registry
        self.device_analytics = device_analytics
        self.last: dict[str, Any] = {
            "status": "Waiting", "engine": "Device Energy Attribution Engine",
            "version": "1.17", "devices": [], "periods": {},
        }
        # v16.0.162: serialize heavyweight Recorder work. UI requests reuse the
        # most recent snapshot instead of starting parallel history scans.
        self._refresh_lock = asyncio.Lock()
        self._last_refresh_monotonic: float = 0.0
        self._cache_seconds = 15 * 60

    @staticmethod
    def _num(value: Any) -> float:
        try:
            return float(value or 0)
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _to_w(value: Any, unit: str | None) -> float:
        v = DeviceEnergyAttributionEngine._num(value)
        return v * 1000.0 if str(unit or '').lower() == 'kw' else v

    def _source_entities(self) -> dict[str, str]:
        m = dict(self.registry.data.get("entity_mappings", {}) or {})
        return {
            "solar": m.get("solar_power", ""),
            "wind": m.get("wind_power", ""),
            "generator": m.get("generator_power", ""),
            "house": m.get("house_power", ""),
            "grid_import": m.get("grid_import_power", ""),
            "grid_export": m.get("grid_export_power", ""),
            "battery_charge": m.get("battery_charge_power", ""),
            "battery_discharge": m.get("battery_discharge_power", ""),
        }

    async def _history_power(
        self, entity_ids: list[str], start: datetime, end: datetime, seconds: int
    ) -> tuple[dict[str, dict[str, float]], dict[str, dict[str, Any]]]:
        """Return aligned power samples plus transparent Recorder diagnostics."""
        ids = list(dict.fromkeys(x for x in entity_ids if x))
        if not ids:
            return {}, {}
        start_utc = dt_util.as_utc(start)
        end_utc = dt_util.as_utc(end)

        def _query():
            with session_scope(hass=self.hass, read_only=True) as session:
                return history.get_significant_states_with_session(
                    self.hass, session, start_utc, end_utc, ids, None,
                    True, False, False, True,
                )

        raw = await get_instance(self.hass).async_add_executor_job(_query)
        result: dict[str, dict[str, float]] = {}
        diagnostics: dict[str, dict[str, Any]] = {}
        for entity_id in ids:
            current = self.hass.states.get(entity_id)
            unit = current.attributes.get("unit_of_measurement") if current else None
            raw_states = list((raw or {}).get(entity_id, []) or [])
            events: list[tuple[datetime, float]] = []
            invalid_states: list[str] = []
            nonzero_count = 0
            for state in raw_states:
                raw_value = str(getattr(state, "state", ""))
                if raw_value.lower() in {"unknown", "unavailable", "none", "nan", ""}:
                    if len(invalid_states) < 5:
                        invalid_states.append(raw_value or "empty")
                    continue
                try:
                    value = self._to_w(raw_value, unit)
                except Exception:
                    if len(invalid_states) < 5:
                        invalid_states.append(raw_value)
                    continue
                changed = state.last_changed or state.last_updated
                if changed is None:
                    continue
                value = max(0.0, value)
                if value > 0:
                    nonzero_count += 1
                events.append((dt_util.as_utc(changed), value))
            events.sort(key=lambda item: item[0])
            diag = {
                "entity_id": entity_id,
                "entity_exists": current is not None,
                "current_state": getattr(current, "state", None),
                "unit": unit,
                "raw_state_count": len(raw_states),
                "numeric_state_count": len(events),
                "nonzero_state_count": nonzero_count,
                "invalid_examples": invalid_states,
                "first_state_at": events[0][0].isoformat() if events else None,
                "last_state_at": events[-1][0].isoformat() if events else None,
                "query_start": start_utc.isoformat(),
                "query_end": end_utc.isoformat(),
                "interval_seconds": seconds,
            }
            if not events:
                result[entity_id] = {}
                diag["aligned_sample_count"] = 0
                sun_state = self.hass.states.get("sun.sun")
                below_horizon = getattr(sun_state, "state", None) == "below_horizon"
                solar_power_state = self.hass.states.get(self._source_entities().get("solar", ""))
                solar_power = self._to_w(
                    getattr(solar_power_state, "state", 0),
                    solar_power_state.attributes.get("unit_of_measurement") if solar_power_state else None,
                )
                sleeping_expected = below_horizon or solar_power <= 1.0
                diag["sleeping_expected"] = sleeping_expected
                diag["diagnostic_status"] = (
                    "sleeping_expected" if sleeping_expected else
                    "entity_not_found" if current is None else
                    "recorder_returned_no_states" if not raw_states else
                    "recorder_states_not_numeric"
                )
                diagnostics[entity_id] = diag
                log = _LOGGER.debug if sleeping_expected else _LOGGER.warning
                log(
                    "DEA diagnostics %s: status=%s raw=%s numeric=%s current=%s unit=%s",
                    entity_id, diag["diagnostic_status"], len(raw_states), len(events),
                    getattr(current, "state", None), unit,
                )
                continue

            samples: dict[str, float] = {}
            pointer = 0
            latest = events[0][1]
            cursor = start_utc
            while cursor < end_utc:
                midpoint = min(cursor + timedelta(seconds=seconds / 2), end_utc)
                while pointer + 1 < len(events) and events[pointer + 1][0] <= midpoint:
                    pointer += 1
                    latest = events[pointer][1]
                samples[cursor.isoformat()] = latest
                cursor += timedelta(seconds=seconds)
            result[entity_id] = samples
            diag["aligned_sample_count"] = len(samples)
            diag["diagnostic_status"] = "history_available"
            diagnostics[entity_id] = diag
            _LOGGER.info(
                "DEA diagnostics %s: raw=%s numeric=%s nonzero=%s aligned=%s unit=%s first=%s last=%s",
                entity_id, len(raw_states), len(events), nonzero_count, len(samples), unit,
                diag["first_state_at"], diag["last_state_at"],
            )
        return result, diagnostics

    async def _energy_counter_intervals(
        self, entity_ids: list[str], start: datetime, end: datetime
    ) -> tuple[dict[str, dict[str, float]], dict[str, dict[str, Any]]]:
        """Read Recorder counter deltas; keep ambiguous intervals unattributed.

        Only increments bounded by two recorded states within 30 minutes and
        the same UTC hour are eligible for hourly source matching. A missing
        baseline, reset, large gap or boundary crossing cannot establish when
        the energy was used and is deliberately excluded.
        """
        ids = list(dict.fromkeys(x for x in entity_ids if x))
        if not ids:
            return {}, {}
        begin, finish = dt_util.as_utc(start), dt_util.as_utc(end)

        def _query():
            with session_scope(hass=self.hass, read_only=True) as session:
                return history.get_significant_states_with_session(
                    self.hass, session, begin, finish, ids, None,
                    True, False, False, True,
                )

        raw = await get_instance(self.hass).async_add_executor_job(_query)
        output, diagnostics = {}, {}
        for entity_id in ids:
            state = self.hass.states.get(entity_id)
            unit = str(state.attributes.get("unit_of_measurement", "") if state else "").lower().strip()
            scale = {"wh": 0.001, "kwh": 1.0, "mwh": 1000.0}.get(unit)
            rows = list((raw or {}).get(entity_id, []) or [])
            events = []
            numeric_states = timestamp_states = invalid_states = 0
            missing_timestamps = 0
            rejected_categories = {"unknown": 0, "unavailable": 0, "empty": 0, "non_numeric": 0, "nonfinite_or_negative": 0, "timestamp_error": 0}
            sample_types = sorted({type(item).__name__ for item in rows})[:4]
            if scale is not None:
                for item in rows:
                    try:
                        raw_state = item.get("state") if isinstance(item, dict) else item.state
                        text_state = str(raw_state).strip().lower() if raw_state is not None else ""
                        if text_state in ("unknown", "unavailable", ""):
                            rejected_categories[text_state or "empty"] += 1
                            invalid_states += 1
                            continue
                        try:
                            number = float(raw_state)
                        except (ValueError, TypeError, OverflowError):
                            rejected_categories["non_numeric"] += 1
                            invalid_states += 1
                            continue
                        if not math.isfinite(number) or number < 0:
                            rejected_categories["nonfinite_or_negative"] += 1
                            invalid_states += 1
                            continue
                        numeric_states += 1
                        raw_stamp = ((item.get("last_changed") or item.get("last_updated"))
                                     if isinstance(item, dict) else
                                     (getattr(item, "last_changed", None) or getattr(item, "last_updated", None)))
                        if isinstance(raw_stamp, str):
                            raw_stamp = dt_util.parse_datetime(raw_stamp)
                        if raw_stamp is None or raw_stamp.tzinfo is None:
                            missing_timestamps += 1
                            rejected_categories["timestamp_error"] += 1
                            continue
                        stamp = dt_util.as_utc(raw_stamp)
                        timestamp_states += 1
                        events.append((stamp, number * scale))
                    except (ValueError, TypeError, OverflowError, AttributeError):
                        invalid_states += 1
                        rejected_categories["timestamp_error"] += 1
            events.sort(key=lambda x: x[0])
            buckets, eligible, excluded = {}, 0, 0
            excluded_long_gap = excluded_cross_hour = excluded_out_of_period = 0
            positive_deltas = 0
            maximum_gap_minutes = 0.0
            for (before, old), (after, new) in zip(events, events[1:]):
                delta = new - old
                if delta <= 0:
                    continue
                positive_deltas += 1
                gap_minutes = max(0.0, (after-before).total_seconds()/60.0)
                maximum_gap_minutes = max(maximum_gap_minutes, gap_minutes)
                if before < begin or after > finish or after <= before:
                    excluded += 1; excluded_out_of_period += 1
                    continue
                if after - before > timedelta(minutes=30):
                    excluded += 1; excluded_long_gap += 1
                    continue
                if before.replace(minute=0, second=0, microsecond=0) != after.replace(minute=0, second=0, microsecond=0):
                    excluded += 1; excluded_cross_hour += 1
                    continue
                key = after.replace(minute=0, second=0, microsecond=0).isoformat()
                buckets[key] = buckets.get(key, 0.0) + delta
                eligible += 1
            output[entity_id] = buckets
            diagnostics[entity_id] = {
                "source": "Recorder lifetime counter transitions",
                "unit": unit, "raw_state_count": len(rows),
                "sample_types": sample_types,
                "unit_supported": scale is not None,
                "numeric_states": numeric_states,
                "timestamp_states": timestamp_states,
                "invalid_states": invalid_states,
                "missing_timestamps": missing_timestamps,
                "rejected_categories": rejected_categories,
                "first_valid_timestamp": events[0][0].isoformat() if events else None,
                "last_valid_timestamp": events[-1][0].isoformat() if events else None,
                "first_valid_kwh": round(events[0][1], 3) if events else None,
                "last_valid_kwh": round(events[-1][1], 3) if events else None,
                "min_counter_kwh": round(min(v for _, v in events), 3) if events else None,
                "max_counter_kwh": round(max(v for _, v in events), 3) if events else None,
                "query_start": begin.isoformat(),
                "query_end": finish.isoformat(),
                "distinct_counter_values": len({v for _, v in events}),
                "distinct_timestamps": len({ts for ts, _ in events}),
                "eligible_intervals": eligible, "excluded_intervals": excluded,
                "positive_deltas": positive_deltas,
                "excluded_long_gap": excluded_long_gap,
                "excluded_cross_hour": excluded_cross_hour,
                "excluded_out_of_period": excluded_out_of_period,
                "maximum_gap_minutes": round(maximum_gap_minutes, 1),
                "eligible_kwh": round(sum(buckets.values()), 3),
                "status": "counter_intervals_available" if buckets else "no_eligible_counter_intervals",
            }
        return output, diagnostics

    async def _counter_statistics_diagnostics(
        self, entity_ids: list[str], start: datetime, end: datetime
    ) -> tuple[dict[str, dict[str, float]], dict[str, dict[str, Any]]]:
        """Read hourly positive counter deltas with provenance and gap checks.

        A sum delta is assigned to the current statistic row's UTC hour
        (the interval whose end contributes that sum), only if adjacent
        statistic rows are exactly one UTC hour apart. Other intervals remain
        unattributed. This is a source-mix estimate, not direct metering.
        """
        ids = list(dict.fromkeys(e for e in entity_ids if e))
        if not ids:
            return {}, {}
        try:
            response = await self.hass.services.async_call(
                "recorder", "get_statistics",
                {
                    "statistic_ids": ids,
                    "start_time": dt_util.as_utc(start) - timedelta(hours=1),
                    "end_time": end,
                    "period": "hour",
                    "types": ["sum", "state"],
                    "units": {"energy": "kWh"},
                },
                blocking=True, return_response=True,
            )
        except Exception as err:
            _LOGGER.debug("DEA counter statistics unavailable: %s", err)
            return {}, {eid: {"status": "statistics_query_failed",
                          "error_type": type(err).__name__} for eid in ids}
        raw = (response or {}).get("statistics", response or {})
        diagnostics = {}
        hourly_deltas = {}
        for eid in ids:
            rows = [r for r in (raw or {}).get(eid, []) if isinstance(r, dict)]
            def _stamp(v):
                if isinstance(v, (float, int)):
                    try:
                        epoch = v / 1000 if abs(v) > 10_000_000_000 else v
                        return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()
                    except (OverflowError, OSError, ValueError):
                        return None
                if isinstance(v, datetime):
                    return dt_util.as_utc(v).isoformat()
                if isinstance(v, str):
                    parsed = dt_util.parse_datetime(v)
                    return dt_util.as_utc(parsed).isoformat() if parsed else None
                return None
            def _numbers(key):
                values = []
                for row in rows:
                    try:
                        value = float(row[key])
                        if math.isfinite(value):
                            values.append(value)
                    except (KeyError, ValueError, TypeError):
                        pass
                return values
            sums = _numbers("sum")
            states = _numbers("state")
            # Recorder sum is in requested kWh. A counter reset or missing
            # hourly statistic makes the interval ineligible, never negative.
            ordered = []
            for row in rows:
                ts = _stamp(row.get("start"))
                try:
                    value = float(row.get("sum"))
                except (ValueError, TypeError):
                    continue
                if ts and math.isfinite(value):
                    ordered.append((datetime.fromisoformat(ts), value))
            timestamps = {}
            for stamp, _ in ordered:
                timestamps[stamp] = timestamps.get(stamp, 0) + 1
            ordered = sorted((stamp, value) for stamp, value in ordered if timestamps[stamp] == 1)
            deltas = {}
            rejected_gaps = rejected_resets = 0
            for (prev_ts, prev_value), (curr_ts, curr_value) in zip(ordered, ordered[1:]):
                if curr_ts - prev_ts != timedelta(hours=1):
                    rejected_gaps += 1
                    continue
                change = curr_value - prev_value
                if change < 0:
                    rejected_resets += 1
                    continue
                if curr_ts >= dt_util.as_utc(start) and curr_ts + timedelta(hours=1) <= dt_util.as_utc(end):
                    deltas[curr_ts.isoformat()] = change
            hourly_deltas[eid] = deltas
            diagnostics[eid] = {
                "eligible_hourly_kwh": round(sum(deltas.values()), 3),
                "eligible_hourly_buckets": len(deltas),
                "rejected_hour_gaps": rejected_gaps,
                "rejected_counter_resets": rejected_resets,
                "status": "statistics_found" if rows else "no_statistics",
                "row_count": len(rows),
                "sum_row_count": len(sums),
                "state_row_count": len(states),
                "first_hour": _stamp(rows[0].get("start")) if rows else None,
                "last_hour": _stamp(rows[-1].get("start")) if rows else None,
                "sum_range": [round(min(sums), 3), round(max(sums), 3)] if sums else None,
                "state_range": [round(min(states), 3), round(max(states), 3)] if states else None,
            }
        return hourly_deltas, diagnostics

    async def _statistics_power(
        self, entity_ids: list[str], start: datetime, end: datetime
    ) -> tuple[dict[str, dict[str, float]], dict[str, dict[str, Any]]]:
        """Return hourly Recorder statistics for long DEA windows.

        Month/week attribution does not need raw state-change resolution. Home
        Assistant's hourly mean power statistics preserve measured timing while
        avoiding multi-week scans of the states table. Entities without eligible
        power statistics remain unavailable here and use DEA's existing explicit
        fallback path; Zeus never fabricates missing history.
        """
        ids = list(dict.fromkeys(x for x in entity_ids if x))
        if not ids:
            return {}, {}
        try:
            response = await self.hass.services.async_call(
                "recorder", "get_statistics",
                {
                    "statistic_ids": ids,
                    "start_time": start,
                    "end_time": end,
                    "period": "hour",
                    "types": ["mean"],
                    "units": {"power": "W"},
                },
                blocking=True, return_response=True,
            )
        except Exception as err:
            _LOGGER.warning("DEA aggregated power statistics query failed: %s", err)
            return {}, {entity_id: {"diagnostic_status": "statistics_query_failed", "error": str(err)} for entity_id in ids}

        raw = (response or {}).get("statistics", response or {})
        result: dict[str, dict[str, float]] = {}
        diagnostics: dict[str, dict[str, Any]] = {}
        for entity_id in ids:
            rows = [row for row in list((raw or {}).get(entity_id) or []) if isinstance(row, dict)]
            samples: dict[str, float] = {}
            duplicates = set()
            for row in rows:
                value = row.get("mean")
                if value is None:
                    continue
                watts = energy_value(value)
                if watts is None:
                    continue
                stamp = row.get("start")
                if isinstance(stamp, (int, float)):
                    try:
                        epoch = stamp / 1000 if abs(stamp) > 10_000_000_000 else stamp
                        dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
                    except (OverflowError, OSError, ValueError):
                        continue
                elif isinstance(stamp, str):
                    dt = dt_util.parse_datetime(stamp)
                else:
                    dt = stamp if isinstance(stamp, datetime) else None
                if dt is None:
                    continue
                key = dt_util.as_utc(dt).isoformat()
                if key in samples:
                    duplicates.add(key)
                samples[key] = watts
            for key in duplicates:
                samples.pop(key, None)
            result[entity_id] = samples
            diagnostics[entity_id] = {
                "entity_id": entity_id,
                "diagnostic_status": "statistics_available" if samples else "statistics_unavailable",
                "statistics_row_count": len(rows),
                "aligned_sample_count": len(samples),
                "query_start": dt_util.as_utc(start).isoformat(),
                "query_end": dt_util.as_utc(end).isoformat(),
                "interval_seconds": 3600,
                "source": "Home Assistant Recorder hourly mean statistics",
            }
        return result, diagnostics

    def cache_is_fresh(self, max_age_seconds: int | None = None) -> bool:
        """Return whether the in-memory DEA snapshot is fresh enough for UI use."""
        import time
        age_limit = self._cache_seconds if max_age_seconds is None else max(0, int(max_age_seconds))
        generated = dt_util.parse_datetime(self.last.get("generated_at") or "")
        epoch = trusted_data_epoch()
        cached_epoch = self.last.get("accounting_start")
        tariffs = (self.registry.data.get("sources") or {}).get("tariffs") or {}
        now = dt_util.now()
        if not (getattr(self, "_pricing_snapshot", {}) == tariffs
                and cached_epoch == (epoch.isoformat() if epoch else None)
                and generated and dt_util.as_local(generated).date() == now.date()
                and (time.monotonic() - self._last_refresh_monotonic) < age_limit):
            return False
        cached_periods = self.last.get("periods") or {}
        for name in (*self.PERIODS, "total"):
            expected = canonical_period_window(name, now).start
            entry = cached_periods.get(name)
            if entry is None:
                return False
            cached = entry.get("start")
            if expected is None:
                if cached:
                    return False
            elif not cached or dt_util.parse_datetime(cached) != expected:
                return False
        return True

    @staticmethod
    def _period_energy(device: dict[str, Any], period: str) -> float | None:
        key = {
            "today": "energy_today_kwh", "week": "energy_week_kwh",
            "month": "energy_month_kwh", "year": "energy_year_kwh",
            "total": "energy_total_kwh",
        }.get(period, "energy_today_kwh")
        available = device.get("energy_periods_available") or ()
        return energy_value(device.get(key)) if period in available else None


    @staticmethod
    def _is_consuming_load(device: dict[str, Any]) -> bool:
        return is_consuming_load(device)

    def _fallback_device_row(self, device: dict[str, Any]) -> dict[str, Any]:
        """Build a minimal analytics-compatible row directly from the registry.

        DEA normally consumes Device Analytics.  During HA startup/reload that
        summary can temporarily be empty even though the registry and live flow
        already contain valid loads.  This keeps DEA attached to the registry
        instead of collapsing to 0-of-0 loads.
        """
        row = dict(device)
        try:
            measured, _method = self.device_analytics._measured_today_energy(device)
        except (AttributeError, TypeError, ValueError):
            measured = None
        row["energy_today_kwh"] = energy_value(measured)
        row["energy_periods_available"] = ["today"] if row["energy_today_kwh"] is not None else []
        row["dea_registry_fallback"] = True
        return row

    def _registered_loads(self) -> list[dict[str, Any]]:
        """Return all registered consuming loads that carry measured evidence.

        Room assignment is presentation metadata and is never an eligibility
        requirement. A registered load is DEA-visible when it has either a
        mapped power sensor or a mapped energy sensor. This is important for
        Home Assistant Energy imported devices such as EV chargers, where the
        energy meter is authoritative even if Recorder power history is still
        warming up.
        """
        def load_key(device: dict[str, Any]) -> str:
            explicit = str(device.get("id") or "").strip()
            if explicit:
                return explicit
            # Older/imported registry rows may not yet have a stable Zeus id.
            # Use measured identity locally so they are not silently dropped.
            return str(
                device.get("energy_entity")
                or device.get("power_entity")
                or device.get("name")
                or device.get("friendly_name")
                or ""
            ).strip()

        registry_loads = []
        for raw in list(self.registry.data.get("devices", []) or []):
            if not self._is_consuming_load(raw):
                continue
            device = dict(raw)
            key = load_key(device)
            if not key:
                continue
            device.setdefault("id", key)
            registry_loads.append(device)

        registry_by_id = {load_key(d): d for d in registry_loads if load_key(d)}

        analytics_rows = []
        for raw in list((self.device_analytics.summary() or {}).get("devices", []) or []):
            if not self._is_consuming_load(raw):
                continue
            device = dict(raw)
            key = load_key(device)
            if not key:
                continue
            device.setdefault("id", key)
            analytics_rows.append(device)
        analytics_by_id = {load_key(d): d for d in analytics_rows if load_key(d)}

        if registry_by_id and set(registry_by_id) - set(analytics_by_id):
            try:
                self.device_analytics.refresh()
                analytics_rows = []
                for raw in list((self.device_analytics.summary() or {}).get("devices", []) or []):
                    if not self._is_consuming_load(raw):
                        continue
                    device = dict(raw)
                    key = load_key(device)
                    if not key:
                        continue
                    device.setdefault("id", key)
                    analytics_rows.append(device)
                analytics_by_id = {load_key(d): d for d in analytics_rows if load_key(d)}
            except Exception as err:
                _LOGGER.warning("DEA device analytics self-heal failed: %s", err)

        result: list[dict[str, Any]] = []
        # DEA follows the same canonical registered-load population surfaced by
        # Device Analytics. Registry metadata is merged when available, but a
        # valid analytics load must never disappear merely because an older
        # registry snapshot is empty or missing that row.
        all_ids = list(dict.fromkeys([*registry_by_id.keys(), *analytics_by_id.keys()]))
        for did in all_ids:
            registered = registry_by_id.get(did)
            analytics = analytics_by_id.get(did)
            if registered is None and analytics is not None:
                merged = dict(analytics)
                merged["dea_population_source"] = "device_analytics"
            elif analytics is None and registered is not None:
                merged = self._fallback_device_row(registered)
                merged["dea_population_source"] = "registry"
            elif registered is not None and analytics is not None:
                merged = {**registered, **analytics}
                for mapping_key in (
                    "power_entity", "energy_entity", "temperature_entity",
                    "cop_entity", "state_entity", "availability_entity",
                ):
                    registry_value = registered.get(mapping_key)
                    if registry_value:
                        merged[mapping_key] = registry_value
                for classification_key in ("type", "category", "role", "device_class"):
                    registry_value = registered.get(classification_key)
                    if registry_value:
                        merged[classification_key] = registry_value
                merged["dea_population_source"] = "registry+device_analytics"
            else:
                continue
            merged["id"] = did
            merged["dea_eligibility"] = (
                "power+energy" if merged.get("power_entity") and merged.get("energy_entity")
                else "power" if merged.get("power_entity")
                else "energy" if merged.get("energy_entity")
                else "unmeasured"
            )
            result.append(merged)
        return result

    async def async_refresh(self, *, force: bool = False) -> dict[str, Any]:
        """Refresh DEA once, reusing fresh results and preventing duplicate scans."""
        if not force and self.cache_is_fresh():
            return self.last
        async with self._refresh_lock:
            if not force and self.cache_is_fresh():
                return self.last
            return await self._async_refresh_locked()

    @staticmethod
    def _household_source_mix(series, stamp):
        """Return bounded, same-hour supply to a metered household in kWh."""
        if not {"house", "grid_import"} <= series.keys() or any(stamp not in rows for rows in series.values()):
            return None
        values = {key: rows[stamp] / 1000 for key, rows in series.items()}
        house = values["house"]
        generation = sum(values.get(key, 0) for key in ("solar", "wind", "generator"))
        sinks = values.get("grid_export", 0) + values.get("battery_charge", 0)
        battery, grid = values.get("battery_discharge", 0), values["grid_import"]
        exported = values.get("grid_export", 0)
        if (house <= 0 or (exported > 0 and (battery > 0 or grid > 0))
                or abs(generation + battery + grid - sinks - house) > max(.05, house * .05)):
            return None
        # Local generation is credited only after export and charging. Any
        # surplus grid/battery energy beyond demand is not attributed to loads.
        local = min(house, max(0, generation - sinks))
        battery_home = min(battery, house - local)
        grid_home = min(grid, house - local - battery_home)
        return {**{key: local * values.get(key, 0) / generation if generation else 0
                   for key in ("solar", "wind", "generator")}, "battery": battery_home, "grid": grid_home}

    async def _async_refresh_locked(self) -> dict[str, Any]:
        registry_devices = list(self.registry.data.get("devices", []) or [])
        registry_with_power = [d for d in registry_devices if d.get("power_entity")]
        registry_with_energy = [d for d in registry_devices if d.get("energy_entity")]
        registry_with_evidence = [d for d in registry_devices if d.get("power_entity") or d.get("energy_entity")]
        registry_consuming = [d for d in registry_with_evidence if self._is_consuming_load(d)]
        devices = self._registered_loads()
        sources = self._source_entities()
        required_sources = [x for x in sources.values() if x]
        now = dt_util.now()

        periods = {name: canonical_period_window(name, now) for name in (*self.PERIODS, "total")}
        # Billing buckets share the same query and household allocation as Year.
        from calendar import monthrange
        from copy import deepcopy

        billing_floor = accounting_year_start(now.date())
        start_of_year = dt_util.start_of_local_day(billing_floor)
        cursor = start_of_year
        epoch = trusted_data_epoch()
        while cursor <= now:
            year = cursor.year + (cursor.month == 12)
            month = cursor.month % 12 + 1
            following = cursor.replace(year=year, month=month,
                                       day=min(billing_floor.day, monthrange(year, month)[1]))
            begin = max(cursor, epoch) if epoch else cursor
            end = min(now, following)
            if begin < end:
                key = "billing:" + cursor.strftime("%Y-%m")
                periods[key] = PeriodWindow(key, begin, end, "Configured billing month")
            cursor = following
        tariffs = deepcopy((self.registry.data.get("sources") or {}).get("tariffs") or {})
        recorder_days = getattr(self.device_analytics, "_recorder_days", {})
        if not isinstance(recorder_days, dict):
            recorder_days = {}
        start = min(window.start for name, window in periods.items() if name != "total")
        power_ids = required_sources + [d.get("power_entity") for d in devices]
        counter_ids = [d.get("energy_entity") for d in devices]
        powers, diagnostics = await self._statistics_power(power_ids, start, now)
        counters, counter_diagnostics = await self._counter_statistics_diagnostics(counter_ids, start, now)
        per_device, period_payload = await self.hass.async_add_executor_job(
            self._allocate_periods, devices, sources, powers, diagnostics,
            counters, counter_diagnostics, periods, now, tariffs, recorder_days,
            getattr(self._finance_analytics, "_ha_finance_meter_hourly", None),
            getattr(self._finance_analytics, "_ha_finance_gross_exclusions", frozenset()),
            getattr(self._finance_analytics, "_ha_finance_other_generation", False),
        )
        payload_devices = list(per_device.values())
        self.last = {
            "status": "Ready" if payload_devices else "Waiting",
            "engine": "Device Energy Attribution Engine", "version": "1.17",
            "generated_at": now.isoformat(), "devices": payload_devices,
            "periods": period_payload,
            "accounting_start": periods["total"].as_dict()["start"],
            "period_authority": {name: window.as_dict() for name, window in periods.items()},
            "method": "All periods share the same complete UTC hourly Recorder observations. Metered totals remain separate from proportional source estimates.",
            "principle": "Unallocated energy stays unknown. Battery discharge is distinct from solar; charging origin is not inferred.",
            "registry_diagnostics": {
                "registered_total": len(registry_devices),
                "registered_with_power_entity": len(registry_with_power),
                "registered_with_energy_entity": len(registry_with_energy),
                "registered_with_measurement_evidence": len(registry_with_evidence),
                "classified_consuming_loads": len(registry_consuming),
                "dea_load_rows": len(devices),
            },
            "safety": "Read-only. Recommendation-only mode; no device control.",
        }
        import time
        self._pricing_snapshot = tariffs
        self._last_refresh_monotonic = time.monotonic()
        self.event_bus.publish("DeviceEnergyAttributionUpdated", "DeviceEnergyAttributionEngine", {"device_count": len(payload_devices)})
        return self.last

    def _allocate_periods(self, devices, sources, powers, diagnostics, counters,
                          counter_diagnostics, periods, now, tariff_config=None, recorder_days=None,
                          site_meter_rows=None, gross_exclusions=frozenset(), other_generation=False):
        """Reconcile in memory on an executor; publish only the compact result."""
        period_payload = {}
        per_device = {str(d["id"]): {"id": d["id"], "name": d.get("name"), "periods": {}} for d in devices}
        keys = ("solar", "wind", "generator", "battery", "grid")
        boundaries = {name: dt_util.as_utc(window.start).isoformat() if window.start else None
                      for name, window in periods.items()}
        ends = {name: dt_util.as_utc(window.end).replace(minute=0, second=0, microsecond=0).isoformat()
                for name, window in periods.items()}
        end = dt_util.as_utc(now).replace(minute=0, second=0, microsecond=0).isoformat()
        rate_for, tariff_reason = device_import_pricer(tariff_config or {}, now)
        source_series = {name: powers.get(entity, {}) for name, entity in sources.items() if entity}
        registered = {}
        used_entities = set()
        for device in devices:
            did = str(device["id"])
            entity_ids = {device.get("power_entity"), device.get("energy_entity")} - {None, ""}
            if did in registered or used_entities.intersection(entity_ids):
                continue
            registered[did] = device
            used_entities.update(entity_ids)
        attribution = {
            did: {name: dict.fromkeys(keys, 0.0) for name in periods} for did in registered
        }
        consumed = {did: dict.fromkeys(periods, 0.0) for did in registered}
        sample_counts = {did: dict.fromkeys(periods, 0) for did in registered}
        allocation_hours = {did: dict.fromkeys(periods, 0) for did in registered}
        counter_series = {did: counters.get(device.get("energy_entity"), {}) for did, device in registered.items()}
        power_series = {did: powers.get(device.get("power_entity"), {}) for did, device in registered.items()}
        timestamps = set().union(*(set(series) for series in (*counter_series.values(), *power_series.values())))
        priced = {did: {name: [0.0, 0.0] for name in periods} for did in registered}
        gross = {did: {name: [0.0, 0.0] for name in periods} for did in registered}
        components = {did: {name: {} for name in periods} for did in registered}
        estimated_hours = {did: dict.fromkeys(periods, 0) for did in registered}
        gross_outcomes = {did: {name: Counter() for name in periods} for did in registered}
        site_rows = {row["start"]: row for row in site_meter_rows or ()}
        for stamp in sorted(timestamps):
            if stamp >= end:
                continue
            names = [name for name, boundary in boundaries.items() if stamp < ends[name] and (not boundary or stamp >= boundary)]
            amounts = {}
            for did in registered:
                value = counter_series[did].get(stamp)
                if value is None:
                    value = power_series[did].get(stamp)
                    value = value / 1000 if value is not None else None
                if value is not None:
                    amounts[did] = value
                    for name in names:
                        consumed[did][name] += value
                        sample_counts[did][name] += 1

            rate = rate_for(datetime.fromisoformat(stamp))
            mix = self._household_source_mix(source_series, stamp)
            device_total = sum(amounts.values())
            if device_total > 0:
                meter = {key: value for key, value in site_rows.get(stamp, {}).items() if key not in gross_exclusions}
                pv, discharge, imported, house, exported, charge = (
                    energy_value(meter.get(key)) for key in
                    ("solar_energy_kwh", "battery_discharge_energy_kwh", "grid_import_energy_kwh",
                     "house_energy_kwh", "grid_export_energy_kwh", "battery_charge_energy_kwh")
                )
                solar, battery = qualified_gross_flows(meter)
                balanced = (None not in (pv, discharge, imported, house, exported, charge)
                            and abs(pv + discharge + imported - house - exported - charge) <= 1e-8)
                exclusive = bool(balanced and house and (solar == house or battery == house))
                supply = sum(mix.values()) if mix else 0
                measured_total = sum(series.get(stamp, 0) for series in counter_series.values())
                for did, value in amounts.items():
                    if value <= 0:
                        continue
                    solar_local = battery_local = None
                    if rate is None:
                        reason = "No valid hourly import tariff"
                    elif other_generation:
                        reason = "Alternate generation prevents source verification"
                    elif not house or (solar is None and battery is None):
                        reason = "Qualified site solar or battery delivery is missing"
                    elif exclusive:
                        if measured_total > house:
                            reason = "Device counters exceed measured household demand"
                        elif stamp not in counter_series[did]:
                            reason = "Exclusive-source hour lacks a device counter"
                        else:
                            solar_local, battery_local = (value, 0.0) if solar == house else (0.0, value)
                            reason = "Exclusive source with measured device energy"
                    elif not mix or not supply or device_total > supply * 1.05 or device_total > house:
                        reason = "Synchronized proportional source allocation is unavailable or over budget"
                    else:
                        fraction = value / max(device_total, supply, house)
                        solar_local = fraction * min(mix["solar"], solar) if solar is not None else None
                        battery_local = fraction * min(mix["battery"], battery) if battery is not None else None
                        reason = ("Site-capped proportional estimate" if solar_local or battery_local else
                                  "No overlap between attributed and qualified local energy")
                    local = (solar_local or 0.0) + (battery_local or 0.0)
                    for name in names:
                        for component, amount in (("solar", solar_local), ("battery", battery_local)):
                            if amount is not None:
                                totals = components[did][name].setdefault(component, [0.0, 0.0])
                                totals[0] += amount
                                totals[1] += amount * rate
                        gross_outcomes[did][name][reason] += 1
                        if local:
                            gross[did][name][0] += local
                            gross[did][name][1] += local * rate
                            if not exclusive:
                                estimated_hours[did][name] += 1

            if not mix or device_total <= 0:
                continue
            supply = sum(mix.values())
            if supply <= 0 or device_total > supply * 1.05:
                continue
            for did, value in amounts.items():
                fraction = min(value / max(device_total, supply), 1)
                for name in names:
                    if value > 0:
                        allocation_hours[did][name] += 1
                    for key in keys:
                        attribution[did][name][key] += fraction * mix[key]
                    if rate is not None:
                        grid = fraction * mix["grid"]
                        priced[did][name][0] += grid
                        priced[did][name][1] += grid * rate

        billing_totals = {}
        for did, device in registered.items():
            days = (recorder_days or {}).get(device.get("energy_entity"), {})
            billing_totals[did] = dict(device.get("_billing_meter") or {})
            bounds = [(name, window.start.date().isoformat(), window.end.date().isoformat(), window.end == now)
                      for name, window in periods.items() if name.startswith("billing:")]
            for day, raw in days.items():
                value = energy_value(raw)
                if value is None:
                    continue
                for name, start_day, end_day, current in bounds:
                    if start_day <= day and (day < end_day or (current and day == end_day)):
                        billing_totals[did][name] = billing_totals[did].get(name, 0.0) + value

        unique_devices = {**{str(device["id"]): device for device in devices}, **registered}
        for name, window in periods.items():
            period_components = {"solar": [], "battery": [], "local": []}
            for did, device in unique_devices.items():
                counts = sample_counts.get(did, {}).get(name, 0)
                meter = self._period_energy(device, name) if did in registered else None
                if name.startswith("billing:"):
                    meter = billing_totals.get(did, {}).get(name)
                if name == "total" and device.get("total_method") == "meter_lifetime_total" and window.start:
                    # A lifetime reading cannot establish an epoch-bounded total.
                    meter = None
                observed = consumed.get(did, {}).get(name, 0.0) if counts else None
                energy = meter if meter is not None else observed
                sources_kwh = attribution.get(did, {}).get(name, dict.fromkeys(keys, 0.0))
                allocated = sum(sources_kwh.values())
                # Conflicting sources or interval estimates cannot overwrite the
                # device total. Suppress the uncertain allocation.
                priced_kwh, subtotal = priced.get(did, {}).get(name, (0.0, 0.0))
                allocation_valid = energy is not None and allocated <= energy + 0.003
                if not allocation_valid:
                    priced_kwh = subtotal = 0.0
                    sources_kwh = dict.fromkeys(keys, 0.0)
                    allocated = 0.0
                unknown = max(0.0, energy - allocated) if energy is not None else None
                complete_meter = meter is not None
                if complete_meter and name != "today" and recorder_days is not None:
                    start = window.start
                    days = recorder_days.get(device.get("energy_entity"), {})
                    day_count = (window.end.date() - start.date()).days if start else 0
                    complete_meter = bool(start and days and all(
                        energy_value(days.get((start.date() + timedelta(days=offset)).isoformat())) is not None
                        for offset in range(day_count + (window.end == now))
                    ))
                finance = device_grid_finance(energy, sources_kwh["grid"], unknown, priced_kwh, subtotal, complete_meter, tariff_reason)
                gross_kwh, gross_value = gross.get(did, {}).get(name, (0.0, 0.0))
                has_gross = energy is not None and 0 < gross_kwh <= energy + 1e-8
                outcomes = gross_outcomes.get(did, {}).get(name, Counter())
                proportional = estimated_hours.get(did, {}).get(name, 0) > 0
                if has_gross:
                    gross_reason = "Site-capped proportional estimate" if proportional else "Exclusive source with measured device energy"
                elif gross_kwh:
                    gross_reason = "Covered local energy exceeds the available period device total"
                else:
                    gross_reason = outcomes.most_common(1)[0][0] if outcomes else "No completed device consumption intervals"
                finance.update(
                    covered_gross_avoided_import_value=round(gross_value, 4) if has_gross else None,
                    covered_gross_avoided_import_kwh=round(gross_kwh, 4) if has_gross else None,
                    gross_coverage_reason=gross_reason,
                    gross_interval_outcomes=dict(outcomes),
                )
                for component in ("solar", "battery"):
                    evidence = components.get(did, {}).get(name, {}).get(component)
                    available = evidence is not None and energy is not None and gross_kwh <= energy + 1e-8
                    kwh, value = evidence if available else (None, None)
                    finance[f"covered_{component}_avoided_import_value"] = round(value, 4) if available else None
                    finance[f"covered_{component}_avoided_import_kwh"] = round(kwh, 4) if available else None
                    if available:
                        period_components[component].append(value)
                if has_gross:
                    period_components["local"].append(gross_value)
                elif energy is not None and all(finance[f"covered_{source}_avoided_import_value"] == 0
                                                 for source in ("solar", "battery")):
                    period_components["local"].append(0.0)
                row = {
                    "finance": finance,
                    "energy_kwh": round(energy, 3) if energy is not None else None,
                    "energy_coverage": "period_total" if meter is not None else "observed_intervals" if counts else "unavailable",
                    "unknown_source_kwh": round(unknown, 3) if unknown is not None else None,
                    "allocation_complete": unknown is not None and unknown <= 1e-9,
                    "period_start": window.as_dict()["start"],
                    "source_mix_verified": False,
                    "source_evidence": {
                        key: bool(did in registered and allocation_valid and (
                            energy == 0 or (allocation_hours[did][name] and channel in source_series)
                        ))
                        for key, channel in (("solar", "solar"), ("battery", "battery_discharge"), ("grid", "grid_import"))
                    },
                    "quality": "Proportional hourly estimate" if allocated else "Source unverified",
                    "attribution_percent_total": round(100 * allocated / energy, 1) if energy else None,
                    "reconciliation_status": "Unavailable" if energy is None else "Balanced",
                    "reconciliation_delta_kwh": 0.0 if energy is not None else None,
                    "fallback_reason": "Duplicate device meter mapping" if did not in registered else
                                       "Historical source coverage incomplete" if unknown or energy is None else None,
                    "sample_count": counts,
                    "power_entity": device.get("power_entity"),
                    "energy_entity": device.get("energy_entity"),
                    "history_diagnostics": diagnostics.get(device.get("power_entity"), {}),
                    "counter_diagnostics": counter_diagnostics.get(device.get("energy_entity"), {}),
                }
                for key, value in sources_kwh.items():
                    row[f"{key}_kwh"] = round(value, 3)
                    row[f"{key}_percent"] = round(100 * value / energy, 1) if energy else None
                row["local_generation_kwh"] = round(sum(sources_kwh[k] for k in ("solar", "wind", "generator")), 3)
                row["local_generation_percent"] = round(100 * row["local_generation_kwh"] / energy, 1) if energy else None
                per_device[did]["periods"][name] = row
            period_payload[name] = {"status": "Ready" if devices else "Waiting", "resolution": "hourly_statistics",
                                    "start": window.start.isoformat() if window.start else None,
                                    "end": now.isoformat(), "device_count": len(devices),
                                    "finance": {f"covered_{source}_avoided_import_value": round(sum(values), 4) if values else None
                                                for source, values in period_components.items()}}

        return per_device, period_payload

    def recorder_summary(self) -> dict[str, Any]:
        """Return compact Recorder-safe metadata; detailed rows stay in memory."""
        data = self.last or {}
        devices = data.get("devices") if isinstance(data.get("devices"), list) else []
        period_details = data.get("periods") if isinstance(data.get("periods"), dict) else {}
        compact_periods: dict[str, Any] = {}
        for period_name in ("today", "week", "month", "year", "total"):
            solar = wind = generator = battery = grid = energy = 0.0
            measured = estimated = review = 0
            for device in devices:
                row = ((device.get("periods") or {}).get(period_name) or {})
                energy += self._num(row.get("energy_kwh"))
                solar += self._num(row.get("solar_kwh"))
                wind += self._num(row.get("wind_kwh"))
                generator += self._num(row.get("generator_kwh"))
                battery += self._num(row.get("battery_kwh"))
                grid += self._num(row.get("grid_kwh"))
                if str(row.get("quality") or "").startswith("Measured power"):
                    measured += 1
                elif row:
                    estimated += 1
                if row.get("reconciliation_status") == "Review":
                    review += 1
            meta = period_details.get(period_name) if isinstance(period_details.get(period_name), dict) else {}
            compact_periods[period_name] = {
                "status": meta.get("status", "Estimated" if estimated else "Waiting"),
                "resolution": meta.get("resolution"),
                "device_count": measured + estimated,
                "measured_devices": measured,
                "estimated_devices": estimated,
                "energy_kwh": round(energy, 3),
                "solar_kwh": round(solar, 3),
                "wind_kwh": round(wind, 3),
                "generator_kwh": round(generator, 3),
                "local_generation_kwh": round(solar + wind + generator, 3),
                "battery_kwh": round(battery, 3),
                "grid_kwh": round(grid, 3),
                "reconciliation_status": "Balanced" if review == 0 else "Review",
                "reconciliation_review_devices": review,
                "attributed_total_kwh": round(solar + wind + generator + battery + grid, 3),
                "reconciliation_delta_kwh": round(energy - (solar + wind + generator + battery + grid), 4),
            }
        return {
            "status": data.get("status", "Waiting"),
            "engine": data.get("engine", "Device Energy Attribution Engine"),
            "version": data.get("version", "1.12"),
            "generated_at": data.get("generated_at"),
            "device_count": len(devices),
            "periods": compact_periods,
            "details_storage": "runtime_memory_via_websocket",
            "websocket_type": "aion_ems_zeus/device_energy_attribution",
            "recorder_safe": True,
            "safety": data.get("safety"),
        }

    def summary(self) -> dict[str, Any]:
        return self.last
