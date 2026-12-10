"""Read-only, administrator-scoped data for the approved Zeus graphs."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.components.http import StaticPathConfig
from homeassistant.components.frontend import DATA_PANELS, async_remove_panel
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .measurement_evidence import energy_value, finite_number
from .period_authority import canonical_period_windows

OBSOLETE_PANEL = "aion-ems-zeus-visual-lab"
ASSETS = f"/api/{DOMAIN}/graphs"
ENERGY_FIELDS = (
    "house_energy_kwh", "solar_energy_kwh", "grid_import_energy_kwh",
    "grid_export_energy_kwh", "battery_charge_energy_kwh", "battery_discharge_energy_kwh",
)


async def register_graph_resources(hass):
    key = f"{DOMAIN}_graphs_registered"
    if not hass.data.get(key):
        root = Path(__file__).parent / "frontend" / "graphs"
        await hass.http.async_register_static_paths([
            StaticPathConfig(f"{ASSETS}/{file}", str(root / file), False)
            for file in ("graphs.js", "data.js", "standalone.js", "integration.js", "echarts.esm.min.js")
        ])
        websocket_api.async_register_command(hass, snapshot)
        websocket_api.async_register_command(hass, heat)
        websocket_api.async_register_command(hass, forecast_day)
        hass.data[key] = True
    if OBSOLETE_PANEL in hass.data.get(DATA_PANELS, {}):
        async_remove_panel(hass, OBSOLETE_PANEL)


def hourly_energy(rows, now):
    """Project bounded, cached Recorder meter rows with the existing tariff resolver."""
    cutoff = now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    start = cutoff - timedelta(days=31)
    indexed = {}
    for row in (rows or [])[-50:]:
        try:
            stamp = datetime.fromisoformat(row["start"])
        except (KeyError, TypeError, ValueError):
            continue
        if stamp.tzinfo is None or not start <= stamp < cutoff:
            continue
        stamp = stamp.astimezone(timezone.utc)
        if stamp in indexed:
            indexed[stamp] = None
            continue
        values = {field: energy_value(row.get(field)) for field in ENERGY_FIELDS}
        indexed[stamp] = {
            "at": stamp.isoformat(), **values,
            "import_cost": None,
        }
    return [row for _, row in sorted(indexed.items()) if row is not None]


def forecast_hours(engine):
    days = []
    for day in list(engine._hourly_frozen)[-14:]:
        if not day.get("actuals_paired"):
            continue
        hours = []
        for row in day.get("hours", [])[:25]:
            stamp = row["start_utc"]
            original = energy_value(row.get("original_w"))
            candidate = energy_value(row.get("v3_candidate_w"))
            hours.append({"at": stamp, "v2": original / 1000 if original is not None else None,
                          "candidate": candidate / 1000 if candidate is not None else None,
                          })
        days.append({"date": day["target_date"], "hours": hours, "accuracy": day.get("accuracy")})
    return days


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/graph_snapshot",
    vol.Optional("with_finance", default=False): bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def snapshot(hass, connection, msg):
    core = hass.data.get(DOMAIN, {}).get("core")
    if core is None:
        connection.send_error(msg["id"], "not_ready", "Zeus is not ready")
        return
    now = dt_util.now()
    inputs = core.finance._history_inputs
    rows = (getattr(inputs[1], "_ha_finance_meter_hourly", None)
            if inputs and inputs[0] == core.finance._mapping_scope() else None)
    cfg = deepcopy(core.registry.data.get("sources", {}).get("tariffs", {}))
    from .graph_finance import finance_periods, today_intervals

    generation = core.finance._history_generation
    include_finance = msg["with_finance"]
    analytics = inputs[1] if inputs and inputs[0] == core.finance._mapping_scope() else None
    history_cache = core.finance._history_cache
    canonical = (history_cache[1] if include_finance and history_cache
                 and history_cache[0] == core.finance._history_key(cfg, now) else None)

    def project():
        energy = today_intervals(hourly_energy(rows, now), now)
        finance = (finance_periods(core.finance, analytics, cfg, now, canonical) if include_finance and analytics is not None else {})
        return energy, finance

    energy, finance = await hass.async_add_executor_job(project)
    lab = getattr(getattr(core, "v3_shadow_sensor", None), "_lab_payload", None) or {}
    connection.send_result(msg["id"], {
        "hourly_energy": energy,
        "finance_periods": finance if generation == core.finance._history_generation
                           and cfg == core.registry.data.get("sources", {}).get("tariffs", {}) else {},
        "finance_generation": generation,
        "hourly_forecast": forecast_hours(core.prediction_accuracy),
        "daily_forecast": lab.get("paired_forecast_history", []),
        "timezone": str(dt_util.DEFAULT_TIME_ZONE),
        "local_date": now.date().isoformat(),
    })


def heat_series(raw, mappings, units, start, end):
    series = {}
    for key, entity in mappings.items():
        items = sorted(raw.get(entity, []), key=lambda row: row.last_changed)
        readings = {}
        for row in items:
            stamp = max(start, row.last_changed)
            if stamp > end:
                continue
            if key in {"heating", "compressor"}:
                value = {"on": 1, "off": 0}.get(row.state)
            else:
                value = finite_number(row.state)
                if key in {"power", "thermal"}:
                    scale = {"W": 1, "kW": 1000, "MW": 1_000_000}.get(units.get(key))
                    value = value * scale if value is not None and scale else None
            readings[stamp] = value
        if key in {"heating", "compressor"} and readings:
            readings[end] = readings[next(reversed(readings))]
        series[key] = [{"at": stamp.isoformat(), "value": value} for stamp, value in readings.items()]

    from bisect import bisect_right
    activity = {key: [(row["at"], row["value"]) for row in series.get(key, [])]
                for key in ("heating", "compressor")}
    times = sorted({stamp for stream in activity.values() for stamp, _ in stream})
    stamps = {key: [stamp for stamp, _ in stream] for key, stream in activity.items()}

    def value_at(key, stamp):
        index = bisect_right(stamps[key], stamp) - 1
        return activity[key][index][1] if index >= 0 else None

    joined = [{"at": stamp, **{key: value_at(key, stamp) for key in activity}} for stamp in times]
    heat_hours = []
    hour = start
    while hour + timedelta(hours=1) <= end:
        right = hour + timedelta(hours=1)
        boundaries = [hour, *[datetime.fromisoformat(stamp) for stamp in stamps["heating"]
                               if hour.isoformat() < stamp < right.isoformat()], right]
        values = [(b-a, value_at("heating", a.isoformat()))
                  for a, b in zip(boundaries, boundaries[1:])]
        if all(value is not None for _, value in values):
            heat_hours.append({"at": hour.isoformat(),
                               "heat_minutes": sum(delta.total_seconds()/60 for delta, value in values if value == 1)})
        hour = right
    return {"series": series, "activity": joined, "heat_hours": heat_hours,
            "speed_unit": units.get("speed"), "temperature_unit": units.get("outside")}


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/graph_heat",
    vol.Optional("period", default="today"): vol.In(("today", "week", "month", "year")),
})
@websocket_api.require_admin
@websocket_api.async_response
async def heat(hass, connection, msg):
    from homeassistant.components.recorder import get_instance, history
    from homeassistant.components.recorder.util import session_scope

    core = hass.data.get(DOMAIN, {}).get("core")
    device = next((row for row in core.registry.data.get("devices", [])
                   if row.get("type") == "heat_pump"), {}) if core else {}
    keys = {"power": "power_entity", "thermal": "thermal_power_entity", "cop": "cop_entity",
            "speed": "compressor_speed_entity", "outside": "outdoor_temperature_entity",
            }
    mappings = {key: device[field] for key, field in keys.items() if device.get(field)}
    period = msg["period"]
    now = dt_util.now()
    window = canonical_period_windows(now)[period]
    start, end = dt_util.as_utc(window.start), dt_util.as_utc(now)
    if period != "today":
        from homeassistant.components.recorder.statistics import get_metadata, statistics_during_period
        from .graph_heat import aggregate_heat, period_buckets

        # Whole-unit metered totals only. Do not combine mismatched circuit
        # denominators or use the live COP sensor as a historical average.
        meters = {
            "power": device.get("total_input_electrical_energy_entity"),
            "thermal": device.get("total_input_thermal_energy_entity"),
            "speed": mappings.get("speed"), "outside": mappings.get("outside"),
        }
        if meters["power"] and meters["power"] == meters["thermal"]:
            meters["power"] = meters["thermal"] = None
        stat_ids = {meters[key] for key in ("power", "thermal", "speed", "outside") if meters[key]}
        units = {key: state.attributes.get("unit_of_measurement") for key in ("speed", "outside")
                 if meters[key] and (state := hass.states.get(meters[key]))}
        zone = dt_util.DEFAULT_TIME_ZONE
        # Bound all reads to the configured period and a maximum civil year.
        start = max(start, end - timedelta(days=366))
        groups = period_buckets(start, end, period, zone)

        def historical():
            if not groups:
                return {"series": {}, "activity": []}
            first, last = groups[0][0], groups[-1][-1] + timedelta(hours=1)
            metadata = get_metadata(hass, statistic_ids=stat_ids) if stat_ids else {}
            qualified = dict(meters)
            for key in ("power", "thermal", "speed", "outside"):
                meta = metadata.get(meters[key], (None, {}))[1]
                if key in {"power", "thermal"}:
                    if not meta.get("has_sum") or meta.get("unit_of_measurement") not in {"Wh", "kWh", "MWh"}:
                        qualified[key] = None
                elif not meta.get("has_mean") or meta.get("unit_of_measurement") != units.get(key):
                    qualified[key] = None
            eligible = {qualified[key] for key in ("power", "thermal", "speed", "outside") if qualified[key]}
            stats = statistics_during_period(hass, first, last, eligible, "hour",
                                            {"energy": "kWh"}, {"mean", "change"}) if eligible else {}
            return aggregate_heat(stats, qualified, {}, groups, zone)

        result = await get_instance(hass).async_add_executor_job(historical)
        connection.send_result(msg["id"], {**result, "period": period, "start": start.isoformat(),
                               "end": end.isoformat(), "speed_unit": units.get("speed"),
                               "temperature_unit": units.get("outside")})
        return
    if not mappings:
        connection.send_result(msg["id"], {"period": period, "series": {}, "activity": []})
        return
    ids = list(dict.fromkeys(mappings.values()))
    units = {key: state.attributes.get("unit_of_measurement") for key, entity in mappings.items()
             if (state := hass.states.get(entity))}
    def query():
        with session_scope(hass=hass, read_only=True) as session:
            raw = history.get_significant_states_with_session(
                hass, session, start, end, ids, None, True, False, False, True,
            )
        return heat_series(raw, mappings, units, start, end)

    result = await get_instance(hass).async_add_executor_job(query)
    connection.send_result(msg["id"], {**result, "period": period,
                           "start": start.isoformat(), "end": end.isoformat()})


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/graph_forecast_day",
    vol.Required("date"): vol.Match(r"^\d{4}-\d{2}-\d{2}$"),
})
@websocket_api.require_admin
@websocket_api.async_response
async def forecast_day(hass, connection, msg):
    core = hass.data.get(DOMAIN, {}).get("core")
    if not core:
        connection.send_result(msg["id"], {"actual": []})
        return
    day = next((item for item in list(core.prediction_accuracy._hourly_frozen)[-14:]
                if item.get("target_date") == msg["date"] and item.get("actuals_paired")), None)
    ids = day.get("statistic_ids", []) if day else []
    expected = {datetime.fromisoformat(row["start_utc"]) for row in day.get("hours", [])} if day else set()
    if not ids or len(expected) not in {23, 24, 25}:
        connection.send_result(msg["id"], {"actual": []})
        return
    response = await hass.services.async_call("recorder", "get_statistics", {
        "statistic_ids": ids, "start_time": min(expected), "end_time": max(expected)+timedelta(hours=1),
        "period": "hour", "types": ["change"], "units": {"energy": "kWh"},
    }, blocking=True, return_response=True)
    raw = (response or {}).get("statistics", response or {})
    by_source = []
    for entity in ids:
        values = {}
        for row in raw.get(entity, []):
            stamp = row.get("start")
            stamp = (datetime.fromtimestamp(stamp, timezone.utc) if isinstance(stamp, (int, float))
                     else dt_util.parse_datetime(stamp) if isinstance(stamp, str) else None)
            value = energy_value(row.get("change"))
            if stamp in expected and stamp not in values:
                values[stamp] = value
            elif stamp in values:
                values[stamp] = None
        if set(values) != expected or None in values.values():
            connection.send_result(msg["id"], {"actual": []})
            return
        by_source.append(values)
    connection.send_result(msg["id"], {"actual": [
        {"at": stamp.isoformat(), "actual": sum(values[stamp] for values in by_source)}
        for stamp in sorted(expected)
    ], "basis": "current_recorder_revision_of_qualified_source_set"})
