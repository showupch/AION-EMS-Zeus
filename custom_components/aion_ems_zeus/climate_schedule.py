"""Opt-in, persistent room-temperature schedules. No energy control coupling."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from homeassistant.helpers.storage import Store
from homeassistant.helpers.event import async_track_time_interval, async_track_state_change_event
from homeassistant.core import CoreState, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.file import WriteError
from homeassistant.util.json import SerializationError
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

class ClimateStorageError(HomeAssistantError):
    """A climate configuration write could not be committed."""


class ClimateScheduleStore(Store):
    """Use HA storage format and atomic writes, with errors visible to callers."""

    async def async_save(self, data):
        if self.hass.state is CoreState.stopping:
            raise ClimateStorageError("Home Assistant is stopping")
        await super().async_save(data)

    async def _async_write_data(self, data):
        # HA Store normally logs these exceptions and returns to the caller.
        try:
            await super()._async_write_data(data)
        except (WriteError, SerializationError) as exc:
            raise ClimateStorageError("Home Assistant storage write failed") from exc


class ClimateScheduleManager:
    def __init__(self, hass):
        self.hass = hass
        self.store = ClimateScheduleStore(hass, 1, "aion_ems_zeus_climate_schedules", atomic_writes=True)
        self._save_lock = asyncio.Lock()
        self._tick_lock = asyncio.Lock()
        self._stopping = False
        self.visibility_store = Store(hass, 1, "aion_ems_zeus_climate_visibility")
        self.hidden_entities = set()
        self._visibility_lock = asyncio.Lock()
        self.schedules = {}
        self.control_permissions = {}
        self._last_applied = {}
        self._unsubscribe = None
        self._unsubscribe_state = None
        self._manual_override = {}
        self._command_in_flight = set()
        self._expected_ack = {}
        self._failed_period = {}
        self.last_command_status = {}

    async def async_start(self):
        try:
            visibility = await self.visibility_store.async_load() or {}
        except Exception:
            _LOGGER.exception("Unable to load Zeus climate visibility")
            visibility = {}
        hidden = visibility.get("hidden", []) if isinstance(visibility, dict) else []
        if isinstance(hidden, list):
            self.hidden_entities = {
                entity_id for entity_id in hidden
                if isinstance(entity_id, str) and entity_id.startswith("climate.")
            }
        data = await self.store.async_load() or {}
        self.schedules = data.get("schedules", {}) if isinstance(data, dict) else {}
        self.control_permissions = data.get("control_permissions", {}) if isinstance(data, dict) else {}
        # Restore manual overrides before the first scheduler tick so a restart
        # cannot silently undo a user's thermostat adjustment.
        stored_overrides = data.get("manual_overrides", {}) if isinstance(data, dict) else {}
        if isinstance(stored_overrides, dict):
            for entity_id, key in stored_overrides.items():
                if entity_id in self.schedules and isinstance(key, list) and len(key) == 4:
                    self._manual_override[entity_id] = tuple(key)
        self._unsubscribe = async_track_time_interval(self.hass, self._tick, timedelta(seconds=30))
        self._unsubscribe_state = async_track_state_change_event(self.hass, list(self.schedules), self._on_target_change)
        await self._tick(None)

    async def async_stop(self):
        self._stopping = True
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None
        if self._unsubscribe_state:
            self._unsubscribe_state()
            self._unsubscribe_state = None
        async with self._tick_lock, self._save_lock:
            # An already submitted thermostat command or storage write must
            # finish before a reloaded manager takes over.
            if self._unsubscribe_state:
                self._unsubscribe_state()
                self._unsubscribe_state = None

    async def _save_configuration(self, schedules, permissions):
        await self.store.async_save({
            "schedules": schedules,
            "control_permissions": permissions,
            "manual_overrides": {
                entity_id: list(key) for entity_id, key in self._manual_override.items()
                if entity_id in schedules
            },
        })

    async def _persist_override(self):
        async with self._save_lock:
            try:
                await self._save_configuration(self.schedules, self.control_permissions)
            except (OSError, ClimateStorageError):
                _LOGGER.exception("Unable to persist Zeus climate manual override")

    async def async_set_hidden(self, entity_id, hidden):
        async with self._visibility_lock:
            if not entity_id.startswith("climate.") or (
                hidden and entity_id not in self.hass.states.async_entity_ids("climate")
            ):
                raise ValueError("A valid climate entity is required")
            updated = self.hidden_entities.copy()
            if hidden:
                updated.add(entity_id)
            else:
                updated.discard(entity_id)
            if updated != self.hidden_entities:
                await self.visibility_store.async_save({"hidden": sorted(updated)})
                self.hidden_entities = updated
            return sorted(self.hidden_entities)

    async def async_set_control(self, entity_id, allowed):
        if entity_id not in self.hass.states.async_entity_ids("climate"):
            raise ValueError("A valid climate entity is required")
        async with self._save_lock:
            if self._stopping:
                raise ClimateStorageError("Climate scheduler is stopping")
            permissions = {**self.control_permissions, entity_id: bool(allowed)}
            await self._save_configuration(self.schedules, permissions)
            self.control_permissions = permissions
        return bool(allowed)

    async def async_save(self, entity_id, enabled, days, slots):
        if not isinstance(entity_id, str) or not entity_id.startswith("climate.") or entity_id not in self.hass.states.async_entity_ids("climate"):
            raise ValueError("A valid existing climate entity is required")
        if not isinstance(days, list) or not days or any(type(x) is not int or x not in range(7) for x in days):
            raise ValueError("Choose valid weekdays")
        if not isinstance(slots, list) or len(slots) > 24:
            raise ValueError("Invalid number of periods")
        state = self.hass.states.get(entity_id)
        minimum = float(state.attributes.get("min_temp", 5))
        maximum = float(state.attributes.get("max_temp", 35))
        cleaned = []
        def minute(value):
            if not (isinstance(value, str) and len(value) == 5 and value[2] == ":"
                    and value[:2].isdigit() and value[3:].isdigit()
                    and 0 <= int(value[:2]) < 24 and 0 <= int(value[3:]) < 60):
                raise ValueError("Invalid time")
            return int(value[:2]) * 60 + int(value[3:])

        for slot in slots:
            if not isinstance(slot, dict):
                raise ValueError("Invalid period")
            start, end = slot.get("from"), slot.get("to")
            a, b = minute(start), minute(end)
            if a == b:
                raise ValueError("A period must have a nonzero duration")
            try:
                target = float(slot.get("temperature"))
            except (TypeError, ValueError, OverflowError):
                raise ValueError("Invalid target temperature") from None
            import math
            if not math.isfinite(target) or not minimum <= target <= maximum:
                raise ValueError("Target outside thermostat limits")
            cleaned.append({"from": start, "to": end, "temperature": target})
        cleaned.sort(key=lambda x: x["from"])
        # Build a circular week of intervals. Midnight ends and overnight
        # carry-over are handled for every selected start day, including Sun→Mon.
        intervals = []
        for day in set(days):
            for slot in cleaned:
                a, b = minute(slot["from"]), minute(slot["to"])
                if b <= a:
                    b += 1440
                start = day * 1440 + a
                end = day * 1440 + b
                for shift in (-10080, 0, 10080):
                    intervals.append((start + shift, end + shift))
        intervals.sort()
        if any(left[1] > right[0] for left, right in zip(intervals, intervals[1:])):
            raise ValueError("Overlapping periods are not allowed")
        if enabled and not cleaned:
            raise ValueError("An enabled schedule needs at least one period")
        schedule = {"enabled": bool(enabled), "days": sorted(set(days)), "slots": cleaned}
        async with self._save_lock:
            if self._stopping:
                raise ClimateStorageError("Climate scheduler is stopping")
            schedules = {**self.schedules, entity_id: schedule}
            await self._save_configuration(schedules, self.control_permissions)
            self.schedules = schedules
            if self._unsubscribe_state:
                self._unsubscribe_state()
            self._unsubscribe_state = async_track_state_change_event(
                self.hass, list(self.schedules), self._on_target_change
            )
        return schedule

    @callback
    def _on_target_change(self, event):
        """Honor manual changes until the next scheduled period starts.

        A command sent by Zeus is not considered a manual override.  HA may
        report an acknowledgement shortly after the service call completes.
        """
        entity_id = event.data.get("entity_id")
        if entity_id in self._command_in_flight or entity_id not in self._last_applied:
            return
        old = event.data.get("old_state")
        new = event.data.get("new_state")
        if old is None or new is None:
            return
        try:
            old_target = float(old.attributes.get("temperature"))
            new_target = float(new.attributes.get("temperature"))
        except (TypeError, ValueError):
            return
        if abs(new_target - old_target) < 0.1:
            return
        expected = self._expected_ack.get(entity_id)
        if expected is not None and abs(new_target - expected) < 0.1:
            self._expected_ack.pop(entity_id, None)
            return
        self._expected_ack.pop(entity_id, None)
        # Only suppress further commands for the already-applied period.
        self._manual_override[entity_id] = self._last_applied[entity_id]
        self.last_command_status[entity_id] = "manual_override"
        self.hass.async_create_task(self._persist_override())

    async def _tick(self, _now):
        if self._stopping or self._tick_lock.locked():
            return
        async with self._tick_lock:
            await self._apply_schedules()

    async def _apply_schedules(self):
        local = dt_util.as_local(dt_util.utcnow())
        weekday = local.weekday()
        current_time = local.strftime("%H:%M")
        yesterday = (weekday - 1) % 7
        for entity_id, schedule in list(self.schedules.items()):
            if self._stopping:
                break
            if (not schedule.get("enabled") or not self.control_permissions.get(entity_id, False)
                    or entity_id in self._command_in_flight
                    or self.schedules.get(entity_id) is not schedule):
                continue
            state = self.hass.states.get(entity_id)
            if state is None or state.state in ("unknown", "unavailable"):
                continue
            days = schedule.get("days", [])
            slots = schedule.get("slots", [])
            # A slot crossing midnight belongs to its start weekday. At
            # 00:00–end, honor yesterday's enabled schedule as well.
            slot = next((s for s in slots if weekday in days and
                         (s["from"] <= current_time < s["to"] if s["from"] < s["to"]
                          else current_time >= s["from"])), None)
            carried = False
            if slot is None:
                slot = next((s for s in slots if yesterday in days and
                             s["from"] > s["to"] and current_time < s["to"]), None)
                carried = slot is not None
            if slot is None:
                continue  # Gaps and period ends never change the thermostat.
            key = ((local.date() - timedelta(days=1) if carried else local.date()).isoformat(), slot["from"], slot["to"], slot["temperature"])
            if self._manual_override.get(entity_id) == key:
                self.last_command_status[entity_id] = "manual_override"
                continue
            if self._last_applied.get(entity_id) == key or self._failed_period.get(entity_id) == key:
                continue
            if entity_id in self._manual_override:
                self._manual_override.pop(entity_id, None)
                self.hass.async_create_task(self._persist_override())
            # If a human has changed the thermostat during the active period,
            # do not repeatedly override that manual choice.
            try:
                target = float(state.attributes.get("temperature"))
                if abs(target - slot["temperature"]) < 0.1:
                    self._last_applied[entity_id] = key
                    self.last_command_status[entity_id] = "already_at_target"
                    continue
                self._command_in_flight.add(entity_id)
                self._expected_ack[entity_id] = slot["temperature"]
                try:
                    await self.hass.services.async_call("climate","set_temperature",{"entity_id":entity_id,"temperature":slot["temperature"]},blocking=True)
                finally:
                    self._command_in_flight.discard(entity_id)
                self._last_applied[entity_id] = key
                self.last_command_status[entity_id] = "command_sent"
            except Exception:
                self._expected_ack.pop(entity_id, None)
                self._failed_period[entity_id] = key
                self.last_command_status[entity_id] = "command_failed"
                _LOGGER.exception("Unable to apply Zeus climate schedule for %s", entity_id)
