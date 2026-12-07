"""Finance and fixed-tariff calculations for AION EMS Zeus."""

from __future__ import annotations

import asyncio
import copy
import logging
from types import SimpleNamespace

from datetime import datetime, timezone, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from homeassistant.util import dt as dt_util

from ..finance_evidence import NET_EVIDENCE_REASON, fixed_today_values, forecast_grid_outlook, price_interval, schedule_tariff_pricer
from ..period_authority import accounting_year_start, canonical_period_windows
from ..finance_payback import qualify_payback
from ..finance_practical_payback import estimate_payback
from ..measurement_evidence import energy_value, finite_number


_LOGGER = logging.getLogger(__name__)


class FinanceEngine:
    """Calculate transparent financial values from measured daily energy."""

    def __init__(self, event_bus, registry, analytics, device_analytics, data_quality, forecast=None, *, hass=None, publish_history=None) -> None:
        self.event_bus = event_bus
        self.registry = registry
        self.analytics = analytics
        self.device_analytics = device_analytics
        self.data_quality = data_quality
        self.forecast = forecast
        self._hass = hass
        self._publish_history = publish_history
        self._history_task = None
        self._history_cache = None
        self._history_inputs = None
        self._history_generation = 0
        self._history_capture_running = False
        self._closed = False
        self.last: dict[str, Any] = {"status": "Not configured"}

    @staticmethod
    def _num(value: Any) -> float:
        try:
            value = float(value)
            return value if value >= 0 else 0.0
        except (TypeError, ValueError):
            return 0.0

    def _state_energy_kwh(self, entity_id: str | None) -> float:
        """Read a mapped energy entity and normalize Wh/kWh/MWh to kWh."""
        entity_id = str(entity_id or "").strip()
        if not entity_id:
            return 0.0
        state = self.analytics.hass.states.get(entity_id)
        if state is None or str(state.state).lower() in {"unknown", "unavailable", "none", ""}:
            return 0.0
        try:
            value = max(float(state.state), 0.0)
        except (TypeError, ValueError):
            return 0.0
        unit = str(state.attributes.get("unit_of_measurement") or "").strip().lower()
        if unit == "wh":
            value /= 1000.0
        elif unit == "mwh":
            value *= 1000.0
        elif unit != "kwh":
            return 0.0
        return value

    def _canonical_battery_today(self, today: dict[str, Any], key: str, mapping_field: str) -> tuple[float, str]:
        """Resolve current-day battery energy without allowing a stale layer to zero it."""
        candidates: list[tuple[float, str]] = [(self._num(today.get(key)), "analytics_period")]
        now_key = dt_util.now().date().isoformat()
        raw_daily = ((getattr(self.analytics, "data_lake", None).data or {}).get("daily_summaries", {})
                     if getattr(self.analytics, "data_lake", None) is not None else {})
        raw_today = dict((raw_daily or {}).get(now_key) or {})
        candidates.append((self._num(raw_today.get(key)), "datalake_today"))

        # Battery Statistics reads the current Home Assistant Energy history from
        # Analytics' recorder cache. Finance must consult that exact same cache so
        # the value shown as "Discharged Today" cannot diverge from Battery Support.
        ha_days = getattr(self.analytics, "_ha_energy_days", {}) or {}
        ha_today = ((ha_days.get(key) or {}).get(now_key) if isinstance(ha_days, dict) else None)
        candidates.append((self._num(ha_today), "analytics_ha_energy_today"))

        mappings = dict((getattr(self.registry, "data", {}) or {}).get("entity_mappings", {}) or {})
        mapped_entity = str(mappings.get(mapping_field) or "").strip()
        total_field = mapping_field.replace("_today", "_total") if mapping_field.endswith("_today") else ""
        total_entity = str(mappings.get(total_field) or "").strip() if total_field else ""
        duplicate_today_total = bool(mapped_entity and total_entity and mapped_entity == total_entity)

        # If the "today" slot points to the exact same entity as the cumulative
        # total slot, the raw state is a lifetime counter and must not compete
        # with canonical daily/Recorder values in Finance.
        if not duplicate_today_total:
            mapped = self._state_energy_kwh(mapped_entity)
            candidates.append((mapped, f"mapped:{mapped_entity}" if mapped_entity else "mapped_daily"))

        value, source = max(candidates, key=lambda item: item[0])
        return value, source


    @staticmethod
    def _minute_of_day(value: str) -> int | None:
        try:
            hh, mm = str(value).strip().split(":", 1)
            h, m = int(hh), int(mm)
            if not (0 <= h <= 23 and 0 <= m <= 59):
                return None
            return h * 60 + m
        except (TypeError, ValueError):
            return None

    def _tou_periods(self, cfg: dict[str, Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for index, raw in enumerate(list(cfg.get("tou_periods") or [])):
            if not isinstance(raw, dict):
                continue
            start = self._minute_of_day(raw.get("start"))
            end = self._minute_of_day(raw.get("end"))
            if start is None or end is None or start == end:
                continue
            out.append({
                "id": str(raw.get("id") or f"period_{index+1}"),
                "name": str(raw.get("name") or f"Period {index+1}")[:40],
                "start": str(raw.get("start")),
                "end": str(raw.get("end")),
                "start_minute": start,
                "end_minute": end,
                "import_tariff": finite_number(raw.get("import_tariff")),
            })
        return out

    @staticmethod
    def _dynamic_slots(cfg: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        for raw in list(cfg.get("dynamic_prices") or []):
            if not isinstance(raw, dict):
                continue
            try:
                start = datetime.fromisoformat(str(raw.get("start") or ""))
                end = datetime.fromisoformat(str(raw.get("end") or ""))
                rate = float(raw.get("price_per_kwh"))
            except (TypeError, ValueError):
                continue
            if start.tzinfo is None or end.tzinfo is None or end <= start or finite_number(rate) is None:
                continue
            out.append({"start": start, "end": end, "price_per_kwh": rate, "price": raw.get("price")})
        return sorted(out, key=lambda x: x["start"])

    @staticmethod
    def _dynamic_rate_for_datetime(when: datetime, slots: list[dict[str, Any]]) -> tuple[float | None, str]:
        probe = when if when.tzinfo is not None else when.replace(tzinfo=timezone.utc)
        for item in slots:
            if item["start"] <= probe < item["end"]:
                return float(item["price_per_kwh"]), f"{dt_util.as_local(item['start']).strftime('%H:%M')}–{dt_util.as_local(item['end']).strftime('%H:%M')}"
        return None, "No price slot"

    @staticmethod
    def _dynamic_rate_for_hour(stamp, slots):
        finish = stamp + timedelta(hours=1)
        matching = [slot for slot in slots if slot["start"] < finish and slot["end"] > stamp]
        if len(matching) == 1 and matching[0]["start"] <= stamp and matching[0]["end"] >= finish:
            return matching[0]["price_per_kwh"]
        return None

    def _dynamic_hourly_values(self, slots, export_rate, export_depreciation=None, *, now=None, extended=False):
        rows, source = self._finance_hourly_grid_rows()
        now = now or dt_util.now()

        def rates(stamp):
            rate = self._dynamic_rate_for_hour(stamp, slots)
            if rate is None:
                return None, None
            # A current fixed export rate cannot price historical slots.
            today = dt_util.as_local(stamp).date() == now.date()
            export = rate - export_depreciation if today and export_depreciation is not None else None
            return rate, export

        return price_interval(rows, rates, now, source, extended=extended)

    @staticmethod
    def _period_matches(minute: int, start: int, end: int) -> bool:
        return start <= minute < end if start < end else (minute >= start or minute < end)

    def _tou_rate_for_datetime(self, when: datetime, periods: list[dict[str, Any]]) -> tuple[float, str]:
        local = dt_util.as_local(when)
        minute = local.hour * 60 + local.minute
        for item in periods:
            if self._period_matches(minute, item["start_minute"], item["end_minute"]):
                return item["import_tariff"], str(item["name"])
        return None, "Uncovered"

    def _finance_hourly_grid_rows(self) -> tuple[list[dict[str, Any]], str]:
        """Return best available hourly grid evidence for pricing.

        Canonical energy-statistic change rows remain authoritative.  When those
        rows do not carry grid import/export evidence (common on smart-meter-only
        sites using sensor.zeus_import/export), fall back to Recorder hourly mean
        power integrated by Analytics.  This preserves the no-extra-template-
        sensor design without inventing a house-consumption dependency.
        """
        def indexed(rows):
            intervals = {}
            for row in rows:
                if not isinstance(row, dict):
                    continue
                try:
                    stamp = datetime.fromisoformat(str(row.get("start")))
                except ValueError:
                    continue
                if stamp.tzinfo is None:
                    continue
                stamp = stamp.astimezone(timezone.utc)
                intervals[stamp] = row if stamp not in intervals else None
            return intervals

        meter_rows = getattr(self.analytics, "_ha_finance_meter_hourly", None)
        if meter_rows is None:
            meter_rows = getattr(self.analytics, "_ha_consumption_hourly", [])
        canonical = indexed(meter_rows or [])
        qualified = getattr(self.analytics, "_ha_finance_meter_hourly", None) is not None
        excluded = getattr(self.analytics, "_ha_finance_gross_exclusions", None) or frozenset()
        other_generation = getattr(self.analytics, "_ha_finance_other_generation", False)
        fallback = indexed(getattr(self.analytics, "_ha_finance_grid_hourly", []) or [])
        rows = []
        used_meter = used_power = False
        for stamp in sorted(canonical.keys() | fallback.keys()):
            meter = canonical.get(stamp) or {}
            power = fallback.get(stamp) or {}
            row = {"start": stamp.isoformat()}
            for key in ("grid_import_energy_kwh", "grid_export_energy_kwh"):
                value = energy_value(meter.get(key))
                if value is not None:
                    row[key] = value
                    used_meter = True
                elif (value := energy_value(power.get(key))) is not None:
                    row[key] = value
                    used_power = True
            if qualified and meter:
                row["gross_meter_evidence"] = {
                    key: value for key, value in meter.items() if key != "start" and key not in excluded
                }
                row["gross_meter_evidence"]["other_generation_possible"] = other_generation
            if len(row) > 1:
                rows.append(row)
        source = (
            "mixed_energy_statistics_and_hourly_power_estimates" if used_meter and used_power else
            "canonical_energy_statistics" if used_meter else
            "recorder_grid_power_hourly_fallback" if used_power else "no_hourly_grid_evidence"
        )
        return rows, source

    def _tou_hourly_values(self, periods, export_rate, config=None, *, now=None, extended=False):
        rows, source = self._finance_hourly_grid_rows()
        now = now or dt_util.now()
        config = config or {"tariff_mode": "time_of_use", "tou_periods": periods, "export_tariff": export_rate}
        rates = schedule_tariff_pricer(config, now, legacy_today=True)
        basis = ("_dated_tou_tariff_estimate" if config.get("saved_at") or config.get("effective_from")
                 else "_current_tou_schedule_estimate")
        versions = [config, *(config.get("tariff_schedule_history") or [])]
        confirmed = any(isinstance(version, dict) and version.get("user_valid_from") for version in versions)
        return price_interval(rows, rates, now, source + basis + ("_user_confirmed" if confirmed else ""), extended=extended)

    def _compute_history(self, cfg, now):
        if not cfg.get("enabled"):
            return {}
        mode = str(cfg.get("tariff_mode") or "fixed").lower()
        export = finite_number(cfg.get("export_tariff"))
        if mode == "time_of_use" and (periods := self._tou_periods(cfg)):
            return self._tou_hourly_values(periods, export, cfg, now=now, extended=True)
        if mode == "dynamic" and (slots := self._dynamic_slots(cfg)):
            depreciation = finite_number(cfg.get("export_depreciation"))
            return self._dynamic_hourly_values(
                slots, export, depreciation if depreciation is not None and depreciation >= 0 else None,
                now=now, extended=True,
            )
        if mode == "fixed" and any(cfg.get(key) for key in (
            "saved_at", "effective_from", "fixed_tariff_history", "tariff_schedule_history"
        )):
            rows, source = self._finance_hourly_grid_rows()
            versions = [cfg, *(cfg.get("tariff_schedule_history") or [])]
            confirmed = any(isinstance(version, dict) and version.get("user_valid_from") for version in versions)
            return price_interval(
                rows, schedule_tariff_pricer(cfg, now), now,
                source + "_dated_fixed_tariff" + ("_user_confirmed" if confirmed else ""), extended=True,
            )
        return {}

    def _mapping_scope(self):
        data = self.registry.data
        return (
            dict(data.get("entity_mappings") or {}),
            tuple(str(device.get("id")) for device in data.get("devices", []) if device.get("hybrid_inverter")),
        )

    async def async_capture_history(self, refresh_recorder):
        if self._closed or self._history_capture_running:
            return
        self._history_capture_running = True
        try:
            scope = self._mapping_scope()
            await refresh_recorder()
            if self._closed or scope != self._mapping_scope():
                return
            # Recorder replaces these lists instead of mutating published rows.
            fields = (
                "_ha_finance_meter_hourly", "_ha_consumption_hourly", "_ha_finance_grid_hourly",
                "_ha_finance_gross_exclusions", "_ha_finance_other_generation", "_ha_finance_meter_audit",
            )
            self._history_inputs = (scope, SimpleNamespace(**{
                key: getattr(self.analytics, key, None) for key in fields
            }))
            self._history_generation += 1
        finally:
            self._history_capture_running = False

    def _history_key(self, cfg, now):
        return (
            cfg, self._history_generation, self._mapping_scope(),
            now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0),
            tuple(window.start for window in canonical_period_windows(now).values()),
        )

    def _request_history(self, cfg, now):
        if self._closed or not cfg.get("enabled") or self._history_inputs is None:
            return {}
        scope, snapshot = self._history_inputs
        key = self._history_key(cfg, now)
        if key[2] != scope:
            return {}
        if self._history_cache is not None and self._history_cache[0] == key:
            return self._history_cache[1]
        if self._history_task is None:
            detached_key = (copy.deepcopy(cfg), *key[1:])
            self._history_task = self._hass.async_create_task(
                self._async_price_history(detached_key, now, snapshot), "Zeus historical finance",
            )
        return {}

    async def _async_price_history(self, key, now, snapshot):
        worker = copy.copy(self)
        worker.analytics = snapshot
        try:
            result = await self._hass.async_add_executor_job(worker._compute_history, key[0], now)
            current_cfg = self.registry.data.get("sources", {}).get("tariffs", {})
            if not self._closed and key == self._history_key(current_cfg, dt_util.now()):
                self._history_cache = (key, {**result, "_generation": key[1]})
                self.refresh()
                if self._publish_history is not None:
                    await self._publish_history("finance_history_ready")
        except Exception:
            _LOGGER.exception("Zeus historical finance snapshot failed")
        finally:
            self._history_task = None

    async def async_close(self):
        self._closed = True
        if self._history_task is not None:
            self._history_task.cancel()
            await asyncio.gather(self._history_task, return_exceptions=True)
        self._history_inputs = None
        self._history_cache = None

    def refresh(self) -> dict[str, Any]:
        now = dt_util.now()
        cfg = self.registry.data.get("sources", {}).get("tariffs", {})
        currency = str(cfg.get("currency") or "CHF").upper()[:4]
        enabled = bool(cfg.get("enabled"))
        tariff_mode = str(cfg.get("tariff_mode") or "fixed").lower()
        tou_periods = self._tou_periods(cfg) if tariff_mode == "time_of_use" else []
        dynamic_slots = self._dynamic_slots(cfg) if tariff_mode == "dynamic" else []
        configured_export_rate = finite_number(cfg.get("export_tariff"))
        export_rate = configured_export_rate if configured_export_rate is not None else 0.0
        raw_depreciation = cfg.get("export_depreciation")
        try:
            export_depreciation = float(raw_depreciation) if raw_depreciation not in (None, "") else None
        except (TypeError, ValueError):
            export_depreciation = None
        if export_depreciation is not None and (not finite_number(export_depreciation) == export_depreciation or export_depreciation < 0):
            export_depreciation = None
        standing = energy_value(cfg.get("standing_charge"))
        configured_import_rate = finite_number(cfg.get("import_tariff"))
        active_import_rate = configured_import_rate
        active_tariff_name = "Fixed"
        if tariff_mode == "time_of_use" and tou_periods:
            active_import_rate, active_tariff_name = self._tou_rate_for_datetime(now, tou_periods)
        elif tariff_mode == "dynamic" and dynamic_slots:
            dynamic_rate, active_tariff_name = self._dynamic_rate_for_datetime(now, dynamic_slots)
            active_import_rate = dynamic_rate
        active_export_rate = (active_import_rate - export_depreciation
                              if active_import_rate is not None else None) if tariff_mode == "dynamic" and export_depreciation is not None else configured_export_rate
        today = self.analytics.summary().get("periods", {}).get("today", {})
        imported = self._num(today.get("grid_import_energy_kwh"))
        exported = self._num(today.get("grid_export_energy_kwh"))
        solar = self._num(today.get("solar_energy_kwh"))
        house = self._num(today.get("house_energy_kwh"))
        battery_charge, battery_charge_source = self._canonical_battery_today(
            today, "battery_charge_energy_kwh", "battery_charge_energy_today"
        )
        battery_discharge, battery_discharge_source = self._canonical_battery_today(
            today, "battery_discharge_energy_kwh", "battery_discharge_energy_today"
        )

        # Energy-value flow: direct solar and battery support are valued separately.
        # Canonical Solar Input represents measured site PV on the generation side.
        # Direct solar therefore excludes measured grid export only. Battery charging
        # is a separate flow and must not be subtracted from PV a second time.
        direct_solar = self._num(today.get("direct_solar_consumption_kwh"))
        # A canonical Solar Input can be changed during the current day. Recorder
        # grid totals still cover the whole calendar day, while the new PV
        # integration begins at the source change. If export is greater than the
        # available solar total, that period is provably incomplete. Reconstruct
        # today's local supply from the measured home/grid/battery boundary until
        # the next clean midnight rollover.
        solar_period_complete = solar + 0.05 >= exported
        # Battery Statistics owns the measured discharged-today total. Allocate
        # measured battery support first, then cap direct solar to the remaining
        # home demand. The previous order let direct solar consume all home demand
        # and could therefore force Battery Support to 0 despite a valid measured
        # discharge value.
        local_home_supply = max(0.0, house - imported)
        battery_to_home = min(battery_discharge, local_home_supply)
        remaining_home_after_battery = max(0.0, local_home_supply - battery_to_home)

        if solar_period_complete:
            solar_available_for_home = max(0.0, solar - exported)
            direct_solar = min(solar_available_for_home, remaining_home_after_battery)
        else:
            # Transition-day fallback: preserve the measured battery allocation and
            # assign only the residual local home supply to solar.
            direct_solar = remaining_home_after_battery

        if getattr(self, "_hass", None) is None:
            period_values = self._compute_history(cfg, now)
        else:
            period_values = self._request_history(cfg, now)
        tou_values = period_values if tariff_mode == "time_of_use" else {}
        dynamic_values = period_values if tariff_mode == "dynamic" else {}
        today_priced = dict(period_values.get("today") or {})
        devices = [{
            "id": device.get("id"), "name": device.get("name"),
            "energy_today_kwh": energy_value(device.get("energy_today_kwh"))
                if "today" in device.get("energy_periods_available", ()) else None,
            "estimated_cost": None,
            "energy_source": device.get("method", "unknown"),
        } for device in self.device_analytics.summary().get("devices", [])]
        qualified_today = getattr(self.analytics, "finance_today_measurements", {}) or {}
        missing_history = {"pricing_basis": "unavailable_historical_tariff", "coverage_complete": False}
        reconciled_periods = {
            name: ({**period_values[name], "pricing_basis": period_values[name]["evidence_source"]}
                   if name in period_values else dict(missing_history))
            for name in ("today", "week", "month", "year", "total")
        }
        if enabled and tariff_mode == "fixed":
            reconciled_periods["today"] = {**today_priced, **fixed_today_values(
                qualified_today, configured_import_rate, configured_export_rate,
                energy_value(cfg.get("standing_charge")),
            )}
        if enabled and tariff_mode == "time_of_use":
            today_values = reconciled_periods["today"]
            today_values["standing_cost"] = standing
            expenditure = today_values.get("net_grid_energy_expenditure")
            today_values["net_grid_cashflow"] = (
                round(-expenditure - standing, 4)
                if expenditure is not None and standing is not None else None
            )
        if not enabled:
            reconciled_periods = {name: {"pricing_basis": "tariff_not_configured"}
                                  for name in reconciled_periods}
        for name, window in canonical_period_windows(now).items():
            result = reconciled_periods[name]
            result.setdefault("period_start", window.as_dict()["start"])
            for channel in ("solar", "battery"):
                result.setdefault(f"{channel}_value_reason", "Tariff and home-directed meter evidence unavailable")
            result.setdefault("net_benefit_reason", NET_EVIDENCE_REASON)
        reconciled_today = reconciled_periods["today"]
        confidence = self.data_quality.summary().get("confidence_score")

        payback_cfg = self.registry.data.get("sources", {}).get("payback", {}) or {}
        payback_enabled = bool(payback_cfg.get("enabled"))
        gross_investment = energy_value(payback_cfg.get("gross_investment"))
        subsidy = energy_value(payback_cfg.get("subsidy"))
        annual_maintenance = energy_value(payback_cfg.get("annual_maintenance"))
        system_payback = {
            "configured": payback_enabled and bool(gross_investment),
            "gross_investment": gross_investment if payback_enabled else None,
            "subsidy": subsidy if payback_enabled else None,
            "net_investment": max(0, gross_investment - (subsidy or 0))
                if payback_enabled and gross_investment is not None else None,
            "annual_maintenance": annual_maintenance if payback_enabled else None,
            "commissioning_date": payback_cfg.get("commissioning_date"),
            "measured_energy_value": None, "measured_avoided_import_value": None,
            "measured_export_value": None, "annualized_gross_benefit": None,
            "annualized_net_benefit": None, "simple_payback_years": None,
            "estimated_break_even_date": None, "estimated_recovered_value": None,
            "estimated_recovered_percent": None, "elapsed_days_since_commissioning": None,
            "confidence_label": "Insufficient financial evidence",
            "method": "Payback requires historical tariff coverage, charging costs and net benefit evidence.",
        }

        system_payback.update(qualify_payback(
            payback_cfg, period_values.get("_payback_days", {}), now,
            system_payback["net_investment"], annual_maintenance,
        ))
        system_payback["practical_indicative"] = estimate_payback(
            payback_cfg, period_values.get("_practical_payback_days", {}), now,
            system_payback["net_investment"], annual_maintenance,
        )
        system_payback["method"] = (
            "Verified payback requires net benefit evidence. The indicative unchanged-load scenario "
            "requires 365 consecutive completed local days, all seasons and no storage activity "
            "in the observation window. It subtracts annual maintenance and counts only evidenced recovery."
        )

        # Read-only finance reconciliation: retain the actual inputs and
        # explain differences between hourly pricing and live daily totals.
        priced_import = today_priced.get("import_priced_kwh")
        priced_export = today_priced.get("export_priced_kwh")
        finance_evidence_audit = {
            "canonical_today": {
                "house_kwh": round(house, 4),
                "solar_kwh": round(solar, 4),
                "grid_import_kwh": round(imported, 4),
                "grid_export_kwh": round(exported, 4),
                "battery_discharge_kwh": round(battery_discharge, 4),
            },
            "allocation": {
                "local_home_supply_kwh": round(local_home_supply, 4),
                "battery_to_home_kwh": round(battery_to_home, 4),
                "direct_solar_to_home_kwh": round(direct_solar, 4),
                "solar_period_complete": solar_period_complete,
                "zero_local_supply": local_home_supply <= 0,
                "battery_discharge_source": battery_discharge_source,
            },
            "hourly_pricing": {
                "evidence_source": today_priced.get("evidence_source"),
                "hour_count": today_priced.get("import_priced_hours"),
                "coverage_start": today_priced.get("coverage_start"),
                "coverage_end": today_priced.get("coverage_end"),
                "coverage_complete": today_priced.get("coverage_complete"),
                "grid_import_kwh": priced_import,
                "grid_export_kwh": priced_export,
                "import_delta_vs_canonical_kwh": round(float(priced_import) - imported, 4) if priced_import is not None else None,
                "export_delta_vs_canonical_kwh": round(float(priced_export) - exported, 4) if priced_export is not None else None,
            },
            "note": "Read-only evidence. Completed hourly buckets and live daily totals may cover different time windows.",
        }

        outlook = {}
        if enabled and self.forecast is not None:
            if tariff_mode == "dynamic":
                def outlook_rates(stamp):
                    buy = self._dynamic_rate_for_hour(stamp, dynamic_slots)
                    sell = (buy - export_depreciation if buy is not None else None
                            ) if export_depreciation is not None else configured_export_rate
                    return buy, sell
            else:
                forecast_end = dt_util.start_of_local_day(now + timedelta(days=7))
                outlook_rates = schedule_tariff_pricer(cfg, forecast_end, prospective_from=now)
            forecast = self.forecast.summary()
            outlook = forecast_grid_outlook({
                "status": forecast.get("status"), "forecast_engine_mode": forecast.get("forecast_engine_mode"),
                "finance_hours": getattr(self.forecast, "finance_hours", ()),
            }, now, outlook_rates)

        effective_from = cfg.get("effective_from") or cfg.get("saved_at")
        effective_stamp = dt_util.parse_datetime(effective_from) if isinstance(effective_from, str) else None
        try:
            tariff_zone = ZoneInfo(cfg["tariff_timezone"]) if cfg.get("tariff_timezone") else dt_util.DEFAULT_TIME_ZONE
        except (TypeError, ValueError, ZoneInfoNotFoundError):
            tariff_zone = dt_util.DEFAULT_TIME_ZONE
        effective_date = (effective_stamp.astimezone(tariff_zone).date().isoformat()
                          if effective_stamp is not None and effective_stamp.tzinfo is not None else None)

        self.last = {
            "status": "Ready" if enabled else "Not configured",
            "configured": enabled, "currency": currency, "tariff_mode": tariff_mode,
            "user_valid_from": cfg.get("user_valid_from"),
            "tariff_effective_from": effective_from,
            "tariff_effective_local_date": effective_date,
            "configured_tariff_mode": cfg.get("configured_tariff_mode", tariff_mode if tariff_mode != "dynamic" else None),
            "configured_import_tariff": cfg.get("configured_import_tariff"),
            "configured_tou_periods": list(cfg.get("configured_tou_periods") or []),
            "vat_included": bool(cfg.get("vat_included", True)),
            "import_tariff": active_import_rate if enabled else None,
            "active_import_tariff": active_import_rate if enabled else None,
            "active_tariff_name": active_tariff_name if enabled else None,
            "effective_import_tariff_today": active_import_rate if enabled and tariff_mode == "fixed" else None,
            "tou_periods": [{k: v for k, v in item.items() if k not in {"start_minute", "end_minute"}} for item in tou_periods],
            "finance_period_values": reconciled_periods,
            "history_generation": period_values.get("_generation"),
            "billing_year_start": accounting_year_start(now.date()).isoformat(),
            "financial_outlook": outlook,
            "finance_meter_audit": (
                getattr(self._history_inputs[1], "_ha_finance_meter_audit", {}) or {}
                if getattr(self, "_history_inputs", None) else getattr(self.analytics, "_ha_finance_meter_audit", {})
            ),
            "tou_period_values": {key: value for key, value in tou_values.items() if not key.startswith("_")} if enabled else {},
            "dynamic_period_values": {key: value for key, value in dynamic_values.items() if not key.startswith("_")} if enabled else {},
            "dynamic_prices": [{"start": x["start"].isoformat(), "end": x["end"].isoformat(), "price_per_kwh": x["price_per_kwh"], "price": x.get("price")} for x in dynamic_slots],
            "dynamic_source": cfg.get("dynamic_source"),
            "dynamic_input_unit": cfg.get("dynamic_input_unit"),
            "dynamic_received_at": cfg.get("dynamic_received_at"),
            "dynamic_coverage_start": cfg.get("dynamic_coverage_start"),
            "dynamic_coverage_end": cfg.get("dynamic_coverage_end"),
            "export_tariff": configured_export_rate if enabled else None,
            "export_depreciation": export_depreciation if enabled else None,
            "active_export_tariff": active_export_rate if enabled else None,
            "dynamic_export_pricing": bool(enabled and tariff_mode == "dynamic" and export_depreciation is not None),
            "standing_charge": standing if enabled else None,
            "grid_import_kwh": round(imported, 4), "grid_export_kwh": round(exported, 4),
            "solar_self_consumed_kwh": round(direct_solar, 4),
            "direct_solar_to_home_kwh": round(direct_solar, 4),
            "battery_charge_kwh": round(battery_charge, 4),
            "battery_discharge_kwh": round(battery_discharge, 4),
            "battery_support_to_home_kwh": round(battery_to_home, 4),
            "battery_charge_source": battery_charge_source,
            "battery_discharge_source": battery_discharge_source,
            "grid_cost_today": reconciled_today.get("grid_cost"),
            "export_revenue_today": reconciled_today.get("export_revenue"),
            "solar_value_today": reconciled_today.get("direct_solar_value"),
            "battery_support_value_today": reconciled_today.get("battery_support_value"),
            "avoided_import_value_today": reconciled_today.get("avoided_import_value"),
            "net_benefit_today": reconciled_today.get("net_benefit"),
            "system_payback": system_payback,
            "device_costs": devices, "data_confidence": confidence,
            "generated_at": now.astimezone(timezone.utc).isoformat(),
            "solar_period_complete": solar_period_complete,
            "finance_evidence_audit": finance_evidence_audit,
            "assumptions": (
                "A current fixed tariff or current TOU schedule is a Today estimate. "
                "Historical dynamic values require matching timestamped pricing. "
                "Battery support is gross avoided import value; charging source and loss are not established."
            ),
        }
        return self.last

    def summary(self) -> dict[str, Any]:
        return self.last

__all__ = ["FinanceEngine"]
