"""Admin-only read-only gas Recorder endpoint."""
from datetime import date, timedelta
import json
import time
import logging

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import get_metadata, statistics_during_period
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .gas_energy import UNITS, aggregate, bounds, selected_window
from .period_authority import accounting_year_start, canonical_period_window, trusted_data_epoch

_LOGGER = logging.getLogger(__name__)


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/gas_history", vol.Required("period"): vol.In(["today", "week", "month", "year"]), vol.Optional("date"): str})
@websocket_api.async_response
async def gas_history(hass, connection, msg):
    if not connection.user.is_admin:
        connection.send_error(msg["id"], "unauthorized", "Administrator access required")
        return
    domain_data = hass.data.get(DOMAIN, {})
    core = domain_data.get("core")
    if core is None:
        connection.send_error(msg["id"], "not_ready", "Zeus is not ready")
        return
    def current():
        return core.registry.data.get("home_settings", {}).get("gas_profile", {})
    profile = current()
    if not profile.get("enabled"):
        connection.send_error(msg["id"], "disabled", "Gas support is disabled")
        return
    profile = json.loads(json.dumps(profile))
    period = msg["period"]
    now = dt_util.now()
    raw_day = msg.get("date")
    try:
        selected = date.fromisoformat(raw_day) if raw_day is not None else now.date()
        if raw_day is not None and selected.isoformat() != raw_day:
            raise ValueError("Use YYYY-MM-DD for the selected date.")
        if raw_day is None or selected == now.date():
            window = canonical_period_window(period, now)
            start, end = window.start, window.end
            _, _, first, stop = selected_window(period, selected, now, accounting_year_start)
        else:
            start, end, first, stop = selected_window(period, selected, now, accounting_year_start, trusted_data_epoch())
    except (ValueError, TypeError, OverflowError) as err:
        connection.send_error(msg["id"], "invalid_date", str(err))
        return
    start, end = bounds(start, end)
    range_info = {
        "selected_date": selected.isoformat(),
        "calendar_start": first.isoformat(),
        "calendar_end": min(stop - timedelta(days=1), now.date()).isoformat(),
    }
    key = json.dumps([profile, period, selected.isoformat(), start.isoformat(), end.isoformat()], sort_keys=True)
    meter = profile["meter"]
    if meter in (core.energy_mapping.summary().get("mappings") or {}).values():
        connection.send_error(msg["id"], "mapping_conflict", "Gas meter is also mapped to electrical energy")
        return
    cache = domain_data.setdefault("gas_history_cache", {})
    cached = cache.get(key)
    if cached and time.monotonic() - cached[0] < 120:
        connection.send_result(msg["id"], cached[1])
        return
    zone = dt_util.DEFAULT_TIME_ZONE

    def read():
        rows = []
        if end > start:
            metadata = get_metadata(hass, statistic_ids={meter}).get(meter, (None, {}))[1]
            if not metadata.get("has_sum") or UNITS.get(metadata.get("unit_of_measurement")) != profile["unit"]:
                return {**aggregate(profile, [], start, end, zone, period), **range_info, "status": "statistics_unavailable"}
            cursor = start
            while cursor < end:
                stop = min(cursor + timedelta(days=31), end)
                rows.extend(statistics_during_period(hass, cursor, stop, {meter}, "hour", {}, {"change"}).get(meter, []))
                cursor = stop
        return {**aggregate(profile, rows, start, end, zone, period), **range_info, "status": "ok"}
    try:
        result = await get_instance(hass).async_add_executor_job(read)
    except Exception:
        _LOGGER.exception("Optional gas Recorder query failed")
        connection.send_error(msg["id"], "recorder_unavailable", "Gas meter statistics unavailable")
        return
    if current() != profile:
        connection.send_error(msg["id"], "configuration_changed", "Gas configuration changed; refresh")
        return
    if len(cache) >= 8:
        cache.clear()
    cache[key] = (time.monotonic(), result)
    connection.send_result(msg["id"], result)
