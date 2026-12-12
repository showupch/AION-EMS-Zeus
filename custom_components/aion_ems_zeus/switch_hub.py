"""Generic Home Assistant switch control for Zeus Switch Hub."""

from __future__ import annotations

from asyncio import Lock
from collections import Counter, deque
from datetime import datetime, timedelta, timezone
from math import isfinite
from typing import Any

from homeassistant.helpers.storage import Store
from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .flow_access import flow_section, flow_soc, flow_w


class SwitchHubEngine:
    """Supervised binary switch control using solar surplus or a time window."""

    MIN_ACTION_INTERVAL_SECONDS = 30

    def __init__(self, hass, event_bus, registry, energy_flow) -> None:
        self.hass = hass
        self.event_bus = event_bus
        self.registry = registry
        self.energy_flow = energy_flow
        self._evaluation_lock = Lock()
        self._pending = {}
        self._history = {}
        self._last_event = {}
        self._runtime_store = Store(hass, 1, f"{DOMAIN}.switch_hub_runtime", atomic_writes=True)
        self._runtime_lockouts: dict[str, str] | None = None
        self._last_action_at: dict[str, datetime] = {}
        self._last_known_power_w: dict[str, float] = {}
        self.last: dict[str, Any] = {
            "status": "Ready",
            "device_count": 0,
            "enabled_count": 0,
            "devices": [],
            "safety": "Zeus only actuates devices in Zeus Control mode. Home Assistant Automation mode publishes staged desired-state decisions without operating the switch.",
        }

    @staticmethod
    def _number(value: Any) -> float | None:
        try:
            number = float(value)
            return number if isfinite(number) else None
        except (TypeError, ValueError):
            return None

    def _configs(self) -> list[dict[str, Any]]:
        rows = self.registry.data.get("switch_hub") or []
        return [dict(row) for row in rows if isinstance(row, dict)]

    def prime_from_registry(self) -> None:
        """Expose persisted Switch Hub devices during essential startup.

        This is display-only: never actuate a switch before the normal
        background evaluation/control startup has completed.
        """
        rows = self._configs()
        devices = []
        for index, cfg in enumerate(rows[:30]):
            mode = str(cfg.get("control_mode") or
                       ("zeus" if cfg.get("control_enabled") is True else "observe")).lower()
            switch_entity = str(cfg.get("switch_entity") or "")
            state = self.hass.states.get(switch_entity)
            devices.append({
                **cfg,
                "stage_priority": index + 1,
                "actual_state": state.state if state else "unavailable",
                "automation_ready": False,
                "desired_state": "pending_evaluation",
                "reason": "Saved configuration loaded; awaiting first live evaluation",
            })
        self.last = {
            **self.last,
            "status": "Awaiting evaluation",
            "device_count": len(devices),
            "enabled_count": sum(
                str(d.get("control_mode") or
                    ("zeus" if d.get("control_enabled") is True else "observe"))
                in ("zeus", "home_assistant") for d in devices
            ),
            "devices": devices,
            "safety": "Startup preview only: no switch actuation until live evaluation.",
        }

    def _power_w(self, entity_id: str | None) -> float | None:
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None:
            return None
        number = self._number(state.state)
        if number is None:
            return None
        unit = str(state.attributes.get("unit_of_measurement") or "W").lower()
        if unit == "kw":
            number *= 1000.0
        return max(0.0, number)

    @staticmethod
    def _time_minutes(value: str) -> int:
        hour, minute = map(int, value.split(":"))
        if not (0 <= hour < 24 and 0 <= minute < 60):
            raise ValueError("Time outside local day")
        return 60 * hour + minute

    def _schedule(self, cfg, now):
        """Return the window decision and its starting weekday for overnight runs."""
        if cfg.get("trigger_mode") != "time":
            return True, now.weekday()
        try:
            start = self._time_minutes(cfg.get("on_time") or "22:00")
            stop = self._time_minutes(cfg.get("off_time") or "06:00")
        except (ValueError, AttributeError):
            return False, now.weekday()
        current = now.hour * 60 + now.minute
        if start > stop:
            weekday = (now.weekday() - 1) % 7 if current < stop else now.weekday()
            return current >= start or current < stop, weekday
        return start <= current < stop, now.weekday()

    async def _save_runtime_lockouts(self, lockouts: dict[str, str]) -> None:
        if lockouts != self._runtime_lockouts:
            # Save before publishing OFF or issuing the command, so a reload
            # after either action can restore the lockout.
            await self._runtime_store.async_save(lockouts)
            self._runtime_lockouts = lockouts

    def _cooldown_ready(self, key: str, now: datetime) -> bool:
        previous = self._last_action_at.get(key)
        return previous is None or (now - previous).total_seconds() >= self.MIN_ACTION_INTERVAL_SECONDS

    def _condition(self, condition, flow, now):
        kind = condition["kind"]
        value = condition.get("value", "")
        if kind in {"daylight", "night"}:
            sun = self.hass.states.get("sun.sun")
            if not sun or sun.state not in {"above_horizon", "below_horizon"}:
                return None
            return sun.state == ("above_horizon" if kind == "daylight" else "below_horizon")
        if kind in {"sunrise", "sunset"}:
            today = now.date()
            offset = timedelta(minutes=int(value))
            # Check adjacent dates for offsets that cross midnight.
            for days in (-1, 0, 1):
                event = get_astral_event_date(self.hass, kind, today + timedelta(days=days))
                if event and dt_util.as_local(event + offset).date() == today and now >= event + offset:
                    return True
            return False
        if kind == "solar":
            reading = flow_w(flow, "solar_power")
        elif kind == "soc":
            reading = flow_soc(flow)
        else:
            state = self.hass.states.get(condition.get("entity_id", ""))
            if state is None or state.state in {"unknown", "unavailable"}:
                return None
            if kind == "state":
                return state.state == value
            reading = self._number(state.state)
        limit = self._number(value)
        if self._number(reading) is None or limit is None:
            return None
        return reading <= limit if condition.get("operator") == "at_most" else reading >= limit

    def _rules_match(self, cfg, flow, now, weekday):
        weekdays = cfg.get("weekdays", [])
        if weekdays and weekday not in weekdays:
            return False
        conditions = cfg.get("conditions", [])
        if not conditions:
            return cfg.get("trigger_mode") != "conditions"
        matches = [self._condition(condition, flow, now) for condition in conditions]
        if cfg.get("condition_match") == "any":
            return True if True in matches else None if None in matches else False
        return False if False in matches else None if None in matches else True

    async def async_evaluate(self) -> dict[str, Any]:
        async with self._evaluation_lock:
            return await self._async_evaluate()

    async def _async_evaluate(self) -> dict[str, Any]:
        now_utc = datetime.now(timezone.utc)
        now_local = dt_util.now()

        # Actuator decisions must use the same fresh live flow evidence as Zeus.
        try:
            refreshed = self.energy_flow.refresh()
        except Exception:
            refreshed = None
        flow = refreshed if isinstance(refreshed, dict) else (self.energy_flow.summary() or {})
        grid_evidence_missing = flow_section(flow).get("grid_evidence_missing")
        net_grid_w = None
        if isinstance(refreshed, dict) and not grid_evidence_missing:
            net_grid_w = self._number(flow_w(flow, "net_grid_power"))
        flow_source = "flows_net_grid_power"
        if net_grid_w is None and isinstance(refreshed, dict) and not grid_evidence_missing:
            imp = self._number(flow_w(flow, "grid_import_power"))
            exp = self._number(flow_w(flow, "grid_export_power"))
            if imp is not None and exp is not None and imp >= 0 and exp >= 0:
                net_grid_w = self._number(imp - exp)
                flow_source = "flows_import_export_channels"
        grid_valid = net_grid_w is not None
        if not grid_valid:
            flow_source = "unavailable"
        export_w = max(0.0, -(net_grid_w or 0.0))
        import_w = max(0.0, net_grid_w or 0.0)

        configs = self._configs()[:30]
        counts = Counter(cfg.get("switch_entity") for cfg in configs)
        managed_entities = {
            row.get("control_entity") for row in self.registry.data.get("devices", [])
            if row.get("control_entity")
        }
        keys = {str(cfg.get("id") or cfg.get("switch_entity")) for cfg in configs}
        if self._runtime_lockouts is None:
            saved = await self._runtime_store.async_load()
            self._runtime_lockouts = saved if isinstance(saved, dict) else {}
        configured = {str(cfg.get("id") or cfg.get("switch_entity")): cfg.get("switch_entity")
                      for cfg in configs}
        await self._save_runtime_lockouts({
            key: entity for key, entity in self._runtime_lockouts.items()
            if configured.get(key) == entity
        })
        for cache in (self._pending, self._history, self._last_event, self._last_action_at, self._last_known_power_w):
            for stale in cache.keys() - keys:
                del cache[stale]
        configs = [
            cfg for _, cfg in sorted(
                enumerate(configs), key=lambda pair: (pair[1].get("priority") or pair[0] + 1, pair[0])
            )
        ]
        prepared: list[dict[str, Any]] = []
        controlled_solar_on_w = 0.0

        # First pass: collect state/power evidence. For SOLAR devices already ON,
        # add their present demand back to grid balance. This reconstructs the
        # surplus that existed before Zeus staged those loads on.
        for index, cfg in enumerate(configs):
            switch_entity = str(cfg.get("switch_entity") or "").strip()
            key = str(cfg.get("id") or switch_entity or f"switch_{index}")
            legacy_enabled = cfg.get("control_enabled") is True
            control_mode = str(cfg.get("control_mode") or ("zeus" if legacy_enabled else "observe")).strip().lower()
            if control_mode not in {"observe", "zeus", "home_assistant"}:
                control_mode = "zeus" if legacy_enabled else "observe"
            conflict = counts[switch_entity] > 1 or switch_entity in managed_entities
            decision_enabled = (
                control_mode in {"zeus", "home_assistant"}
                and cfg.get("automation_enabled", True)
                and not conflict
            )
            zeus_actuation_enabled = decision_enabled and control_mode == "zeus"
            trigger = str(cfg.get("trigger_mode") or "surplus")
            power_entity = str(cfg.get("power_entity") or "").strip() or None
            state = self.hass.states.get(switch_entity)
            actual_state = state.state if state else "unavailable"
            actual_on = actual_state == "on"
            window_active, weekday = self._schedule(cfg, now_local)
            rules_match = self._rules_match(cfg, flow, now_local, weekday)
            override = cfg.get("manual_override", "auto")
            measured_power = self._power_w(power_entity)
            if measured_power is not None and measured_power > 5:
                self._last_known_power_w[key] = measured_power
            learned_power = self._last_known_power_w.get(key)

            configured_required = self._number(cfg.get("solar_surplus_w"))
            if configured_required is not None and configured_required > 0:
                required_w = configured_required
            elif learned_power is not None and learned_power > 5:
                required_w = learned_power
            else:
                # Migration/default for alpha.4 Switch Hub rows that did not yet
                # have an explicit per-device Solar threshold.
                required_w = 1000.0

            feedback_w = measured_power if actual_on and measured_power is not None else (
                learned_power if learned_power is not None else required_w
            )
            if decision_enabled and trigger == "surplus" and actual_on and rules_match and override == "auto":
                controlled_solar_on_w += feedback_w

            prepared.append({
                "cfg": cfg,
                "index": index,
                "key": key,
                "switch_entity": switch_entity,
                "enabled": decision_enabled,
                "zeus_actuation_enabled": zeus_actuation_enabled,
                "control_mode": control_mode,
                "trigger": trigger,
                "actual_on": actual_on,
                "actual_state": actual_state,
                "last_changed": state.last_changed if state else now_utc,
                "rules_match": rules_match,
                "window_active": window_active,
                "override": override,
                "conflict": conflict,
                "measured_power": measured_power,
                "learned_power": learned_power,
                "required_w": max(1.0, required_w),
                "feedback_w": max(0.0, feedback_w),
            })

        # Report the reconstructed solar budget, but keep every running load's
        # measured draw committed. Only live export can fund a new start.
        effective_surplus_w = max(0.0, export_w - import_w + controlled_solar_on_w) if grid_valid else 0.0
        remaining_pool_w = export_w
        result_rows: list[dict[str, Any]] = []
        decisions_changed = False

        # A configured Solar threshold is also the minimum live export reserve
        # while a stage is running. If live export falls below that floor, shed
        # only the highest active Solar stage, then re-evaluate on the next loop.
        # One-at-a-time shedding prevents multiple loads from dropping together
        # on a transient measurement.
        shed_key = None
        for item in reversed(prepared):
            if (
                item["enabled"]
                and item["trigger"] == "surplus"
                and item["actual_on"]
                and item["rules_match"]
                and item["override"] == "auto"
                and export_w + 1.0 < item["required_w"]
            ):
                shed_key = item["key"]
                break

        # Reserve each allowed new start before considering the next priority.
        for item in prepared:
            cfg = item["cfg"]
            key = item["key"]
            switch_entity = item["switch_entity"]
            enabled = item["enabled"]
            zeus_actuation_enabled = item["zeus_actuation_enabled"]
            control_mode = item["control_mode"]
            trigger = item["trigger"]
            actual_on = item["actual_on"]
            measured_power = item["measured_power"]
            learned_power = item["learned_power"]
            required_w = item["required_w"]

            desired_on = actual_on
            reason = "Observe only."
            available_for_device_w = remaining_pool_w
            stage_position = item["index"] + 1

            if item["conflict"]:
                self._pending.pop(key, None)
                reason = "Control blocked: another device mapping claims this switch."
            elif not cfg.get("automation_enabled", True):
                self._pending.pop(key, None)
                reason = "Automation paused."
            elif item["actual_state"] not in {"on", "off"}:
                self._pending.pop(key, None)
                reason = "Switch state unavailable."
            elif enabled and switch_entity:
                rules_match = item["rules_match"]
                trigger_clear = rules_match is False
                if trigger == "time":
                    trigger_clear = trigger_clear or not item["window_active"]
                elif trigger == "surplus" and grid_valid and rules_match is True:
                    # Check this device's own live threshold independently of
                    # other pending allocations or the order in which loads shed.
                    threshold = required_w if actual_on else 2.0 * required_w
                    trigger_clear = import_w > 1.0 or export_w + 1.0 < threshold

                locked_out = key in self._runtime_lockouts
                if item["override"] != "auto":
                    desired_on = item["override"] == "on"
                    reason = f"Manual override: {item['override']}."
                elif not item["rules_match"]:
                    desired_on = False
                    reason = "Schedule or conditions are not met."
                elif trigger == "conditions":
                    desired_on = True
                    reason = "Conditions met."
                elif trigger == "time":
                    desired_on = item["window_active"]
                    reason = (
                        f"TIME trigger only · window {cfg.get('on_time') or '22:00'}–{cfg.get('off_time') or '06:00'} "
                        f"is {'active' if desired_on else 'inactive'}. Solar staging is ignored in Time mode."
                    )
                else:
                    available_for_device_w = remaining_pool_w

                    if not grid_valid and not actual_on:
                        desired_on = False
                        reason = "Waiting for a valid grid power reading."
                    elif key == shed_key:
                        desired_on = False
                        reason = (
                            f"SOLAR stage {stage_position} release · live grid export "
                            f"{export_w:.0f} W is below the configured {required_w:.0f} W "
                            f"minimum surplus. Highest active stage is shed first."
                        )
                    elif actual_on:
                        # Lower-priority active stages are held for this cycle if
                        # another higher stage is being shed. The next evaluation
                        # uses the new live export and decides again.
                        desired_on = True
                        if shed_key:
                            reason = (
                                f"SOLAR stage {stage_position} held while a higher stage is "
                                f"released; live export will be re-evaluated next cycle."
                            )
                        else:
                            reason = (
                                f"SOLAR stage {stage_position} held · live export "
                                f"{export_w:.0f} W is at/above the {required_w:.0f} W minimum."
                            )
                    else:
                        # Starting a new load must leave the same configured
                        # minimum surplus behind after its allocation. This
                        # avoids a 600 W stage repeatedly starting at 600–1199 W
                        # export and then immediately violating its 600 W floor.
                        start_required_w = required_w * 2.0
                        desired_on = (
                            grid_valid and import_w <= 1.0
                            and remaining_pool_w + 1.0 >= start_required_w
                        )
                        if desired_on:
                            reason = (
                                f"SOLAR stage {stage_position} allocated {required_w:.0f} W · "
                                f"{available_for_device_w:.0f} W available before this stage · "
                                f"{max(0.0, remaining_pool_w - required_w):.0f} W remains after allocation against the "
                                f"{required_w:.0f} W minimum reserve."
                            )
                        else:
                            reason = (
                                f"SOLAR stage {stage_position} waiting · "
                                f"{available_for_device_w:.0f} W available; "
                                f"{start_required_w:.0f} W is required to start and preserve "
                                f"the {required_w:.0f} W minimum surplus."
                            )

                elapsed = max(0, (now_utc - item["last_changed"]).total_seconds())
                max_runtime = cfg.get("max_runtime", 0) * 60
                if locked_out and trigger_clear and not actual_on:
                    updated = dict(self._runtime_lockouts)
                    del updated[key]
                    await self._save_runtime_lockouts(updated)
                    locked_out = False
                if item["override"] == "auto":
                    if not locked_out and max_runtime and actual_on and elapsed >= max_runtime:
                        await self._save_runtime_lockouts({**self._runtime_lockouts, key: switch_entity})
                        locked_out = True
                    if locked_out:
                        desired_on = False
                        reason = "Maximum runtime reached. Waiting for the trigger to clear."
                    elif actual_on and not desired_on and elapsed < cfg.get("min_runtime", 0) * 60:
                        desired_on = True
                        reason = "Minimum runtime in progress."

                if desired_on == actual_on or item["override"] != "auto":
                    self._pending.pop(key, None)
                elif not locked_out:
                    pending = self._pending.get(key)
                    if pending is None or pending[0] != desired_on:
                        pending = self._pending[key] = (desired_on, now_utc)
                    delay = cfg.get("start_delay" if desired_on else "stop_delay", 0)
                    if (now_utc - pending[1]).total_seconds() < delay:
                        reason = "Start delay in progress." if desired_on else "Stop delay in progress."
                        desired_on = actual_on

                if not actual_on and desired_on:
                    # Keep the existing per-device threshold for staged starts.
                    demand = required_w if trigger == "surplus" and item["override"] == "auto" else item["feedback_w"]
                    remaining_pool_w = max(0.0, remaining_pool_w - demand)

                if desired_on != actual_on:
                    if zeus_actuation_enabled and self._cooldown_ready(key, now_utc):
                        service = "turn_on" if desired_on else "turn_off"
                        current = self._configs()
                        if cfg not in current or sum(row.get("switch_entity") == switch_entity for row in current) != 1:
                            continue
                        if any(row.get("control_entity") == switch_entity for row in self.registry.data.get("devices", [])):
                            continue
                        try:
                            await self.hass.services.async_call(
                                "switch", service, {"entity_id": switch_entity}, blocking=True
                            )
                            self._last_action_at[key] = now_utc
                            self._pending.pop(key, None)
                        except Exception as err:
                            reason = f"Switch command failed: {err}"
                            desired_on = actual_on
                    elif control_mode == "home_assistant":
                        reason = (
                            f"{reason} Home Assistant Automation mode: Zeus publishes the desired "
                            f"{'ON' if desired_on else 'OFF'} decision but does not operate the switch."
                        )

            else:
                self._pending.pop(key, None)

            event = (item["actual_state"], desired_on, reason.split(" · ", 1)[0])
            if event != self._last_event.get(key):
                decisions_changed = True
                self._last_event[key] = event
                self._history.setdefault(key, deque(maxlen=8)).appendleft({
                    "at": now_utc.isoformat(),
                    "actual": item["actual_state"],
                    "desired": "on" if desired_on else "off",
                    "reason": reason,
                })
            result_rows.append({
                **cfg,
                "control_mode": control_mode,
                "control_enabled": zeus_actuation_enabled,
                "decision_enabled": enabled,
                "automation_ready": enabled and control_mode == "home_assistant" and item["actual_state"] in {"on", "off"},
                "actual_state": item["actual_state"],
                "history": list(self._history[key]),
                "desired_state": "on" if desired_on else "off",
                "power_w": measured_power,
                "learned_power_w": learned_power,
                "solar_surplus_w": round(required_w, 1),
                "stage_priority": stage_position,
                "grid_export_w": round(export_w, 1),
                "grid_import_w": round(import_w, 1),
                "effective_surplus_w": round(effective_surplus_w, 1),
                "available_for_device_w": round(available_for_device_w, 1),
                "remaining_surplus_w": round(remaining_pool_w, 1),
                "reason": reason,
            })

        self.last = {
            "status": "Ready",
            "device_count": len(result_rows),
            "enabled_count": sum(1 for row in result_rows if row.get("decision_enabled") is True),
            "zeus_control_count": sum(1 for row in result_rows if row.get("control_mode") == "zeus"),
            "ha_automation_count": sum(1 for row in result_rows if row.get("control_mode") == "home_assistant"),
            "grid_export_w": round(export_w, 1),
            "grid_import_w": round(import_w, 1),
            "controlled_solar_on_w": round(controlled_solar_on_w, 1),
            "effective_surplus_w": round(effective_surplus_w, 1),
            "remaining_surplus_w": round(remaining_pool_w, 1),
            "energy_flow_source": flow_source,
            "devices": result_rows[:30],
            "updated_at": now_utc.isoformat(),
            "anti_chatter_seconds": self.MIN_ACTION_INTERVAL_SECONDS,
            "solar_staging": "Live grid export funds new stages by configured priority. Active load remains committed until the grid measurement shows available export.",
            "safety": "Only explicitly enabled Switch Hub devices may be controlled.",
        }
        if decisions_changed:
            self.hass.bus.async_fire(f"{DOMAIN}_switch_hub_changed")
        return self.last

    def summary(self) -> dict[str, Any]:
        return self.last

