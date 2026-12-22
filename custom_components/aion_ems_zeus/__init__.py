"""AION EMS integration."""

from __future__ import annotations

import logging
from pathlib import Path

from homeassistant.components.http import StaticPathConfig
from homeassistant.components import websocket_api
import voluptuous as vol
from homeassistant.components.panel_custom import async_register_panel
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN, ENERGY_FLOW_PANEL_URL_PATH, COMMAND_CENTER_PANEL_URL_PATH, KIOSK3_PANEL_URL_PATH, FORECAST_LAB_PANEL_URL_PATH, PLATFORMS
from .climate_schedule import ClimateScheduleManager, ClimateStorageError
from .core import AionCore
from .services import async_setup_services, async_unload_services
from .lifecycle import LifecycleManager

_LOGGER = logging.getLogger(__name__)

_FRONTEND_URL = f"/api/{DOMAIN}/frontend/device_manager.js"
_FRONTEND_REGISTERED = f"{DOMAIN}_frontend_registered"
_WEBSOCKET_REGISTERED = f"{DOMAIN}_websocket_registered"


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/security_scan"})
@websocket_api.require_admin
@websocket_api.async_response
async def _websocket_security_scan(hass, connection, msg) -> None:
    """Admin-only read-only Zeus installation audit."""
    from .security_center import scan_zeus_installation
    try:
        result = await hass.async_add_executor_job(scan_zeus_installation)
        connection.send_result(msg["id"], result)
    except Exception:
        # Avoid exposing filesystem paths or exception contents in API errors.
        connection.send_error(msg["id"], "security_scan_failed", "Zeus security scan could not complete")


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/device_energy_attribution"})
@websocket_api.async_response
async def _websocket_device_energy_attribution(hass, connection, msg) -> None:
    """Return full DEA detail from runtime memory without Recorder attributes."""
    core = hass.data.get(DOMAIN, {}).get("core")
    if core is None:
        connection.send_error(msg["id"], "not_ready", "AION EMS is not ready")
        return
    try:
        # v16.0.162: interactive pages consume the cached DEA snapshot. A UI open
        # must not launch another multi-period Recorder workload. The engine
        # refreshes on the normal capture cadence and async_refresh() itself is
        # serialized/cached for explicit configuration refreshes.
        payload = await core.device_energy_attribution.async_refresh()
    except Exception as err:
        connection.send_error(msg["id"], "dea_refresh_failed", str(err))
        return
    connection.send_result(msg["id"], payload)


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/ha_energy_import_preview"})
@websocket_api.async_response
async def _websocket_ha_energy_import_preview(hass, connection, msg) -> None:
    """Return a read-only Home Assistant Energy import preview."""
    core = hass.data.get(DOMAIN, {}).get("core")
    if core is None:
        connection.send_error(msg["id"], "not_ready", "AION EMS is not ready")
        return
    try:
        result = await core.ha_energy_import.async_preview()
    except Exception as err:
        connection.send_error(msg["id"], "ha_energy_import_failed", str(err))
        return
    connection.send_result(msg["id"], result)


def _configuration_backup_payload(core) -> dict:
    """Build a portable Zeus configuration backup without HA Recorder history."""
    import copy
    from datetime import datetime, timezone
    data = copy.deepcopy(core.registry.data)
    # Runtime/audit backup bookkeeping is intentionally not portable configuration.
    data.pop("audit", None)
    data.pop("backups", None)
    return {
        "format": "aion_ems_zeus_configuration",
        "schema_version": 1,
        "zeus_version": core.version,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "registry_schema_version": data.get("schema_version"),
        "configuration": data,
        "excludes": ["Home Assistant Recorder/history", "runtime caches", "audit log", "registry backup history"],
    }


def _entity_references(value, path="configuration"):
    """Yield likely Home Assistant entity references from portable config."""
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = f"{path}.{key}"
            if isinstance(child, str) and (key == "entity_id" or key.endswith("_entity")) and "." in child:
                yield child_path, child
            else:
                yield from _entity_references(child, child_path)
    elif isinstance(value, list):
        for idx, child in enumerate(value):
            yield from _entity_references(child, f"{path}[{idx}]")


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/export_configuration"})
@websocket_api.require_admin
@websocket_api.async_response
async def _websocket_export_configuration(hass, connection, msg) -> None:
    core = hass.data.get(DOMAIN, {}).get("core")
    if core is None:
        connection.send_error(msg["id"], "not_ready", "AION EMS is not ready")
        return
    connection.send_result(msg["id"], _configuration_backup_payload(core))


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/restore_configuration",
    vol.Required("backup"): dict,
    vol.Optional("apply", default=False): bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def _websocket_restore_configuration(hass, connection, msg) -> None:
    import copy
    from .period_authority import configure_accounting_periods
    core = hass.data.get(DOMAIN, {}).get("core")
    if core is None:
        connection.send_error(msg["id"], "not_ready", "AION EMS is not ready")
        return
    backup = msg.get("backup") or {}
    if backup.get("format") != "aion_ems_zeus_configuration" or int(backup.get("schema_version", 0)) != 1:
        connection.send_error(msg["id"], "invalid_backup", "Not a supported Zeus configuration backup")
        return
    config = backup.get("configuration")
    if not isinstance(config, dict) or not isinstance(config.get("devices", []), list) or not isinstance(config.get("entity_mappings", {}), dict):
        connection.send_error(msg["id"], "invalid_backup", "Backup configuration structure is incomplete")
        return
    missing = []
    refs = list(_entity_references(config))
    seen = set()
    for path, entity_id in refs:
        if entity_id in seen:
            continue
        seen.add(entity_id)
        if hass.states.get(entity_id) is None:
            missing.append({"entity_id": entity_id, "path": path})
    result = {
        "valid": True,
        "source_version": str(backup.get("zeus_version") or "unknown"),
        "target_version": core.version,
        "entity_references": len(seen),
        "missing_entities": missing,
        "missing_count": len(missing),
        "can_restore": True,
        "applied": False,
    }
    if not msg.get("apply"):
        connection.send_result(msg["id"], result)
        return
    # Preserve local backup/audit history while replacing portable configuration.
    old_backups = copy.deepcopy(core.registry.data.get("backups", []))
    old_audit = copy.deepcopy(core.registry.data.get("audit", []))
    restored = copy.deepcopy(config)
    restored["backups"] = old_backups
    restored["audit"] = old_audit + [{"action": "restore_portable_configuration", "source_version": result["source_version"], "missing_entities": len(missing)}]
    core.registry.data.clear()
    core.registry.data.update(restored)
    await core.registry.async_save()
    configure_accounting_periods(core.registry.data.get("home_settings") or {})
    core.settings_api.refresh()
    core.energy_mapping.refresh()
    core.refresh_pipeline()
    # Refresh diagnostics so portability/readiness status immediately reflects this HA host.
    try:
        core.qa_diagnostics.refresh()
    except Exception:
        pass
    result["applied"] = True
    connection.send_result(msg["id"], result)



@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/entity_authority_recorder_evidence",
    vol.Required("entity_ids"): [str],
})
@websocket_api.async_response
async def _websocket_entity_authority_recorder_evidence(hass, connection, msg) -> None:
    """Return cached exact Recorder presence for mapped authority entities.

    This deliberately avoids live history expansion.  Entity Authorities only
    needs to know whether Recorder contains evidence for the exact entity_id.
    The result is cached for 15 minutes so opening/rendering the page can never
    turn into a high-frequency Recorder workload.
    """
    import time
    from sqlalchemy import text
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.util import session_scope

    entity_ids = list(dict.fromkeys(
        str(x).strip() for x in msg.get("entity_ids", []) if str(x).strip()
    ))[:100]
    if not entity_ids:
        connection.send_result(msg["id"], {"evidence": {}, "cached": True})
        return

    domain_data = hass.data.setdefault(DOMAIN, {})
    cache = domain_data.setdefault("entity_authority_recorder_cache", {})
    now = time.monotonic()
    ttl = 15 * 60
    evidence = {}
    missing = []
    for entity_id in entity_ids:
        item = cache.get(entity_id)
        if isinstance(item, dict) and now - float(item.get("checked", 0)) < ttl:
            evidence[entity_id] = {
                "available": bool(item.get("available")),
                "cached": True,
                "cache_minutes": 15,
            }
        else:
            missing.append(entity_id)

    if missing:
        def query_exact_presence():
            found = set()
            # Recorder's states_meta/entity_id relationship is the stable source
            # of truth for raw state evidence and works for power as well as
            # energy sensors. Query in chunks to keep parameter lists bounded.
            with session_scope(hass=hass, read_only=True) as session:
                for offset in range(0, len(missing), 50):
                    chunk = missing[offset:offset + 50]
                    params = {f"e{i}": value for i, value in enumerate(chunk)}
                    placeholders = ",".join(f":e{i}" for i in range(len(chunk)))
                    sql = text(
                        "SELECT DISTINCT sm.entity_id "
                        "FROM states_meta sm "
                        "JOIN states s ON s.metadata_id = sm.metadata_id "
                        f"WHERE sm.entity_id IN ({placeholders})"
                    )
                    for row in session.execute(sql, params):
                        if row and row[0]:
                            found.add(str(row[0]))
            return found

        try:
            found = await get_instance(hass).async_add_executor_job(query_exact_presence)
        except Exception as err:
            # One failed verification request must terminate cleanly. The
            # frontend records the attempt and will not retry on every render.
            connection.send_error(msg["id"], "recorder_query_failed", str(err))
            return

        checked = time.monotonic()
        for entity_id in missing:
            available = entity_id in found
            cache[entity_id] = {"available": available, "checked": checked}
            evidence[entity_id] = {
                "available": available,
                "cached": False,
                "cache_minutes": 15,
            }

    connection.send_result(msg["id"], {
        "evidence": evidence,
        "cache_minutes": 15,
    })


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/solar_irradiance_learning"})
@websocket_api.async_response
async def _websocket_solar_irradiance_learning(hass, connection, msg) -> None:
    """Read-only seven-day synchronized local irradiance / PV power evidence.

    Both inputs are mapped authorities. Historical values are binned into
    half-hour intervals; no future prediction or learned correction is applied.
    """
    from datetime import timedelta
    from collections import defaultdict
    from homeassistant.components.recorder import get_instance, history
    from homeassistant.components.recorder.util import session_scope
    from homeassistant.util import dt as dt_util

    core = hass.data.get(DOMAIN, {}).get("core")
    if core is None:
        connection.send_error(msg["id"], "not_ready", "Zeus is not ready")
        return
    station = (core.registry.data.get("sources", {}) or {}).get("local_weather_station", {}) or {}
    irradiance_id = str((station.get("entities") or {}).get("solar_radiation") or "").strip()
    lux_id = str((station.get("entities") or {}).get("illuminance") or "").strip()
    solar_id = str(core.energy_mapping.mappings.get("solar_power") or "").strip()
    if not station.get("enabled") or not irradiance_id:
        connection.send_result(msg["id"], {"status":"unavailable","reason":"No registered on-site irradiance source","samples":0})
        return
    if not solar_id:
        connection.send_result(msg["id"], {"status":"unavailable","reason":"Solar Power source not registered in Zeus Energy Mapping","samples":0,"source_irradiance":irradiance_id,"irradiance_records":0,"solar_records":0,"paired_buckets":0})
        return
    if irradiance_id == solar_id:
        connection.send_result(msg["id"], {"status":"unavailable","reason":"Sources must be independent","samples":0})
        return
    now = dt_util.utcnow()
    start = now - timedelta(days=7)
    # Lux is optional; preserve irradiance/PV diagnostics on sites without it.
    lux_id = lux_id if lux_id not in (irradiance_id, solar_id) else ""
    ids = [irradiance_id, solar_id] + ([lux_id] if lux_id else [])

    def query():
        with session_scope(hass=hass, read_only=True) as session:
            return history.get_significant_states_with_session(
                hass, session, start, now, ids, None, False, False, False, True
            )
    try:
        raw = await get_instance(hass).async_add_executor_job(query)
    except Exception:
        connection.send_result(msg["id"], {"status":"unavailable","reason":"Recorder history request failed","samples":0})
        return

    bins = {}
    counters = {"irradiance": 0, "solar": 0, "lux": 0}
    accepted = {"irradiance": 0, "solar": 0, "lux": 0}
    source_units = {}
    for key, eid in (("irradiance", irradiance_id), ("solar", solar_id), ("lux", lux_id)):
        if not eid: continue
        current = hass.states.get(eid)
        source_units[key] = str(current.attributes.get("unit_of_measurement") or "").strip() if current else ""
        counters[key] = len((raw or {}).get(eid, []))
        for state in (raw or {}).get(eid, []):
            try:
                value = float(state.state)
                unit = str(state.attributes.get("unit_of_measurement") or source_units[key]).strip()
                if key == "irradiance":
                    if unit not in ("W/m²", "W/m2"): continue
                elif key == "lux":
                    if unit.lower() not in ("lx", "lux"): continue
                elif unit == "kW":
                    value *= 1000
                elif unit != "W":
                    continue
                if not 0 <= value < 100000:
                    continue
                stamp = getattr(state, "last_updated", None) or getattr(state, "last_changed", None)
                if stamp is None: continue
                utc = dt_util.as_utc(stamp)
                bucket = utc.replace(minute=(utc.minute//30)*30,second=0,microsecond=0)
                bins.setdefault(bucket, {}).setdefault(key, []).append(value)
                accepted[key] += 1
            except (TypeError, ValueError, OverflowError):
                continue
    paired_buckets = sum(bool(r.get("irradiance") and r.get("solar")) for r in bins.values())
    paired_lux_buckets = sum(bool(r.get("irradiance") and r.get("solar") and r.get("lux")) for r in bins.values())
    samples = []
    for stamp, row in sorted(bins.items()):
        if not row.get("irradiance") or not row.get("solar"): continue
        irr = sum(row["irradiance"])/len(row["irradiance"])
        pv = sum(row["solar"])/len(row["solar"])
        if irr < 50: continue
        local = dt_util.as_local(stamp)
        lux = sum(row["lux"])/len(row["lux"]) if row.get("lux") else None
        samples.append({"time":stamp.isoformat(),"hour":local.hour+local.minute/60,
                        "irradiance_w_m2":round(irr,1),"solar_power_w":round(pv,1),
                        "illuminance_lx":round(lux,1) if lux is not None else None})
    from .engines.irradiance_evidence_quality import summarize_paired_samples
    evidence_quality = summarize_paired_samples(
        (dt_util.as_local(dt_util.parse_datetime(r["time"])),
         r["irradiance_w_m2"], r["solar_power_w"]) for r in samples
    )
    morning = [r for r in samples if r["hour"] < 12]
    afternoon = [r for r in samples if r["hour"] >= 12]
    def summary(rows):
        return {"samples":len(rows),
                "mean_irradiance_w_m2":round(sum(r["irradiance_w_m2"] for r in rows)/len(rows),1) if rows else None,
                "mean_solar_power_kw":round(sum(r["solar_power_w"] for r in rows)/len(rows)/1000,2) if rows else None}
    lux_samples = [r for r in samples if r["illuminance_lx"] is not None]
    def lux_summary(rows):
        return {"samples":len(rows),
                "mean_illuminance_lx":round(sum(r["illuminance_lx"] for r in rows)/len(rows),1) if rows else None,
                "mean_lux_per_w_m2":round(sum(r["illuminance_lx"]/r["irradiance_w_m2"] for r in rows)/len(rows),1) if rows else None}
    connection.send_result(msg["id"],{
        "status":"ready" if samples else "unavailable",
        "reason":None if samples else ("No recorded solar power samples" if not counters["solar"] else "No recorded irradiance samples" if not counters["irradiance"] else "No synchronized daylight Recorder samples"),
        "period":"Last 7 days", "samples":len(samples),
        "source_irradiance":irradiance_id,"source_solar":solar_id,"source_lux":lux_id or None,
        "irradiance_records":counters["irradiance"],"solar_records":counters["solar"],
        "irradiance_accepted":accepted["irradiance"],"solar_accepted":accepted["solar"],
        "paired_buckets":paired_buckets,
        "lux_records":counters["lux"],"lux_accepted":accepted["lux"],
        "paired_lux_buckets":paired_lux_buckets,"paired_daylight_lux_intervals":len(lux_samples),
        "lux":lux_summary(lux_samples),
        "lux_morning":lux_summary([r for r in lux_samples if r["hour"] < 12]),
        "lux_afternoon":lux_summary([r for r in lux_samples if r["hour"] >= 12]),
        "morning":summary(morning),"afternoon":summary(afternoon),
        "evidence_quality":evidence_quality,
        "points":samples[-336:],
        "note":"Read-only paired 30-minute historical samples; not a forecast or physical conversion model."
    })


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/solar_irradiance_daily_calibration"})
@websocket_api.async_response
async def _websocket_solar_irradiance_daily_calibration(hass, connection, msg) -> None:
    """Read-only daily paired Recorder irradiance/PV measurements, no forecast correction."""
    from datetime import timedelta
    from collections import defaultdict
    from homeassistant.components.recorder import get_instance, history
    from homeassistant.components.recorder.util import session_scope
    from homeassistant.util import dt as dt_util

    core = hass.data.get(DOMAIN, {}).get("core")
    if core is None:
        connection.send_error(msg["id"], "not_ready", "Zeus is not ready")
        return
    station = (core.registry.data.get("sources") or {}).get("local_weather_station") or {}
    irradiance = str((station.get("entities") or {}).get("solar_radiation") or "").strip()
    pv = str(core.energy_mapping.mappings.get("solar_power") or "").strip()
    if not station.get("enabled") or not irradiance or not pv or irradiance == pv:
        connection.send_result(msg["id"], {"status":"unavailable","reason":"Independent mapped irradiance and PV power sources required","days":[]})
        return
    now = dt_util.utcnow()
    start = now - timedelta(days=21)
    def query():
        with session_scope(hass=hass, read_only=True) as session:
            return history.get_significant_states_with_session(
                hass, session, start, now, [irradiance,pv], None, False, False, False, True
            )
    try:
        raw = await get_instance(hass).async_add_executor_job(query)
    except Exception:
        connection.send_result(msg["id"], {"status":"unavailable","reason":"Recorder history unavailable","days":[]})
        return
    bins = {}
    counts = {}
    for key, eid in (("irr",irradiance),("pv",pv)):
        states = (raw or {}).get(eid,[]) or []
        counts[key] = len(states)
        current = hass.states.get(eid)
        fallback = str(current.attributes.get("unit_of_measurement") or "") if current else ""
        for state in states:
            try:
                value = float(state.state)
                unit = str(state.attributes.get("unit_of_measurement") or fallback)
                if key == "irr":
                    if unit not in ("W/m²","W/m2"): continue
                elif unit == "kW": value *= 1000
                elif unit != "W": continue
                if not 0 <= value < 100000: continue
                stamp = getattr(state,"last_updated",None) or getattr(state,"last_changed",None)
                if stamp is None: continue
                stamp = dt_util.as_utc(stamp).replace(minute=(stamp.minute//30)*30,second=0,microsecond=0)
                bins.setdefault(stamp,{}).setdefault(key,[]).append(value)
            except (TypeError,ValueError,OverflowError):
                continue
    daily = defaultdict(list)
    validation_samples = []
    for stamp, row in sorted(bins.items()):
        if not row.get("irr") or not row.get("pv"): continue
        irradiance_wm2 = sum(row["irr"])/len(row["irr"])
        pv_w = sum(row["pv"])/len(row["pv"])
        if irradiance_wm2 < 20: continue
        day = dt_util.as_local(stamp).date().isoformat()
        daily[day].append((irradiance_wm2,pv_w))
        validation_samples.append((day, irradiance_wm2, pv_w))
    days=[]
    for day, rows in sorted(daily.items()):
        morning=[x for x in rows if x[0]>=20]
        n=len(morning)
        days.append({
            "date":day, "paired_daylight_buckets":n,
            "peak_irradiance_w_m2":round(max(x[0] for x in rows),1),
            "mean_irradiance_w_m2":round(sum(x[0] for x in rows)/n,1),
            "mean_pv_kw":round(sum(x[1] for x in rows)/n/1000,2),
            "pv_kw_per_100_w_m2":round(sum(x[1] for x in rows)/sum(x[0] for x in rows)/10,3),
            "coverage":"limited" if n < 8 else "sampled",
        })
    from .engines.irradiance_shadow_validation import validate_irradiance_pv
    shadow_validation = validate_irradiance_pv(validation_samples)
    connection.send_result(msg["id"],{
        "shadow_validation": shadow_validation,
        "status":"ready" if days else "unavailable",
        "days":days, "period":"Last 21 days",
        "source_irradiance":irradiance,"source_pv":pv,
        "irradiance_records":counts.get("irr",0),"pv_records":counts.get("pv",0),
        "note":"Paired 30-minute samples only; daily means are not daily kWh and no forecast adjustment is applied.",
    })


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/heat_pump_day_history"})
@websocket_api.async_response
async def _websocket_heat_pump_day_history(hass, connection, msg) -> None:
    from datetime import timedelta
    from homeassistant.components.recorder import get_instance, history
    from homeassistant.components.recorder.util import session_scope
    from homeassistant.util import dt as dt_util
    core = hass.data.get(DOMAIN, {}).get("core")
    if core is None:
        connection.send_error(msg["id"], "not_ready", "AION EMS is not ready"); return
    devices = [d for d in core.registry.data.get("devices", []) if str(d.get("type") or "") == "heat_pump"]
    if not devices:
        connection.send_result(msg["id"], {"series": []}); return
    d = devices[0]
    # Day Status must support both the simple whole-unit Heat Pump mapping and
    # the explicit circuit mappings used by installations that expose Heating /
    # DHW / Cooling independently.  Keep every source identified; the frontend
    # aggregates circuit power only when the whole-unit source is not mapped.
    keys = {
        "power":"power_entity", "thermal":"thermal_power_entity", "cop":"cop_entity",
        "flow":"supply_temperature_entity", "dhw":"dhw_temperature_entity",
        "outside":"outdoor_temperature_entity", "compressor":"compressor_state_entity",
        "heating_electrical":"heating_electrical_power_entity",
        "heating_thermal":"heating_thermal_power_entity",
        "dhw_electrical":"dhw_electrical_power_entity",
        "dhw_thermal":"dhw_thermal_power_entity",
        "cooling_electrical":"cooling_electrical_power_entity",
        "cooling_thermal":"cooling_thermal_power_entity",
    }
    maps = {k:str(d.get(v) or "").strip() for k,v in keys.items()}
    maps = {k:v for k,v in maps.items() if v}
    now=dt_util.now(); start=dt_util.as_utc(dt_util.start_of_local_day(now)); end=dt_util.as_utc(now+timedelta(minutes=1))
    ids=list(dict.fromkeys(maps.values()))
    def query():
        if not ids: return {}
        with session_scope(hass=hass, read_only=True) as session:
            return history.get_significant_states_with_session(hass,session,start,end,ids,None,False,False,False,True)
    try: raw=await get_instance(hass).async_add_executor_job(query)
    except Exception as err:
        connection.send_error(msg["id"],"recorder_query_failed",str(err)); return

    # Thermal history is queried separately. Home Assistant's minimal-response
    # optimization is useful for the mixed graph request above, but for some
    # numeric power sensors it can collapse intermediate values. Keep every
    # recorded state for the mapped Combined Thermal Power entity only.
    thermal_raw = {}
    thermal_id = maps.get("thermal")
    if thermal_id:
        def query_thermal():
            with session_scope(hass=hass, read_only=True) as session:
                return history.get_significant_states_with_session(
                    hass, session, start, end, [thermal_id], None,
                    False, False, False, True
                )
        try:
            thermal_raw = await get_instance(hass).async_add_executor_job(query_thermal)
        except Exception:
            thermal_raw = {}

    rows=[]
    current_units = {}
    for key,eid in maps.items():
        current_state = hass.states.get(eid)
        current_units[key] = current_state.attributes.get("unit_of_measurement") if current_state is not None else None
    for key,eid in maps.items():
        source = thermal_raw if key == "thermal" and (thermal_raw or {}).get(eid) else raw
        for st in list((source or {}).get(eid,[]) or []):
            stamp=getattr(st,"last_changed",None) or getattr(st,"last_updated",None)
            if stamp is None: continue
            try: value=float(st.state)
            except (TypeError,ValueError): value=None
            rows.append({"key":key,"at":dt_util.as_utc(stamp).isoformat(),"value":value,
                         "state":str(st.state),"unit":st.attributes.get("unit_of_measurement") or current_units.get(key)})
    rows.sort(key=lambda x:x["at"])
    connection.send_result(msg["id"],{"series":rows,"mappings":maps,"source":"Home Assistant Recorder","date":dt_util.as_local(start).date().isoformat()})



@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/heat_pump_monthly_energy",
    vol.Optional("circuit", default="heat_pump"): vol.In(("heat_pump", "dhw")),
})
@websocket_api.async_response
async def _websocket_heat_pump_monthly_energy(hass, connection, msg) -> None:
    """Monthly whole-unit HP electrical energy from Recorder statistics only."""
    from datetime import datetime, timedelta
    from calendar import monthrange
    from homeassistant.util import dt as dt_util
    from .period_authority import accounting_year_start, trusted_data_epoch

    core = hass.data.get(DOMAIN, {}).get("core")
    if core is None:
        connection.send_error(msg["id"], "not_ready", "AION EMS is not ready")
        return
    now = dt_util.now()
    start_date = accounting_year_start(now.date())
    start_day = start_date.day
    start_local = dt_util.start_of_local_day(start_date)
    boundaries = [start_local]
    for _ in range(12):
        prev = boundaries[-1]
        y = prev.year + (prev.month == 12)
        m = prev.month % 12 + 1
        boundaries.append(datetime(y, m, min(start_day, monthrange(y, m)[1]), tzinfo=prev.tzinfo))
    epoch = trusted_data_epoch()
    devices = [d for d in core.registry.data.get("devices", []) if str(d.get("type") or "") == "heat_pump"]
    # Whole-unit counter is authoritative; otherwise use exactly two distinct
    # classified electrical circuit counters for split heat pumps.
    ids = []
    source_status = []
    for d in devices:
        whole = str(d.get("energy_entity") or "").strip()
        if whole:
            ids.append(whole)
            source_status.append("whole_unit")
            continue
        heating = str(d.get("heating_electrical_energy_entity") or "").strip()
        dhw = str(d.get("dhw_electrical_energy_entity") or "").strip()
        if d.get("separate_heating_dhw_measurements") is True and heating and dhw and heating != dhw:
            ids.extend((heating, dhw))
            source_status.append("split_heating_dhw")
        else:
            source_status.append("incomplete")
    if msg.get("circuit") == "dhw":
        registered = core.registry.data.get("devices", [])
        ids = [str(d["energy_entity"]) for d in registered
               if d.get("type") in {"dhw", "water_heater", "boiler"} and d.get("energy_entity")]
        ids.extend(str(d["dhw_electrical_energy_entity"]) for d in devices
                   if d.get("separate_heating_dhw_measurements") is True
                   and d.get("dhw_electrical_energy_entity")
                   and d.get("dhw_electrical_energy_entity") not in
                       (d.get("heating_electrical_energy_entity"), d.get("energy_entity")))
        devices = [d for d in registered if d.get("energy_entity") in ids
                   and d.get("type") in {"dhw", "water_heater", "boiler"}]
        source_status = ["whole_unit"] if len(devices) == len(ids) else ["split_heating_dhw"]
    rows = [{"future": boundaries[i] >= now, "month": boundaries[i].strftime("%Y-%m"), "label": boundaries[i].strftime("%b %Y"), "consumption_kwh": None,
             "self_sufficiency": None, "pv_share": None, "grid_share": None, "cost": None} for i in range(12)]
    if not ids or len(ids) != len(set(ids)) or "incomplete" in source_status:
        connection.send_result(msg["id"], {"rows": rows, "status": "Missing or overlapping electrical energy sources", "year_start": start_local.date().isoformat()})
        return
    for eid in ids:
        state = hass.states.get(eid)
        unit = str((state.attributes.get("unit_of_measurement") if state else "") or "")
        if unit not in ("kWh", "Wh", "MWh"):
            connection.send_result(msg["id"], {"rows": rows, "status": f"Invalid energy unit for {eid}", "year_start": start_local.date().isoformat()})
            return
    equivalent = all(status == "whole_unit" for status in source_status)
    raw = {}
    if not equivalent:
        try:
            response = await hass.services.async_call("recorder", "get_statistics", {
                "statistic_ids": ids, "start_time": dt_util.as_utc(max(boundaries[0], epoch) if epoch else boundaries[0]),
                "end_time": dt_util.as_utc(min(now, boundaries[-1])), "period": "day", "types": ["change"],
                "units": {"energy": "kWh"}}, blocking=True, return_response=True)
        except Exception as err:
            connection.send_error(msg["id"], "recorder_query_failed", str(err))
            return
        raw = (response or {}).get("statistics", response or {})
    for i in range(12) if raw else ():
        if boundaries[i] > now:
            continue
        start = max(dt_util.as_utc(boundaries[i]), epoch) if epoch else dt_util.as_utc(boundaries[i])
        end = min(dt_util.as_utc(boundaries[i+1]), dt_util.as_utc(now))
        if start >= end:
            continue
        total = 0.0
        found = False
        found_ids = set()
        for eid in ids:
            for point in (raw or {}).get(eid, []) or []:
                try:
                    at = point.get("start")
                    if isinstance(at, (int, float)):
                        at = dt_util.utc_from_timestamp(at)
                    elif isinstance(at, str):
                        at = dt_util.parse_datetime(at)
                    if at is None or not start <= dt_util.as_utc(at) < end:
                        continue
                    change = float(point["change"])
                    if change < 0:
                        continue
                    total += change
                    found = True
                    found_ids.add(eid)
                except (ValueError, TypeError, KeyError):
                    continue
        if found and len(found_ids) == len(ids):
            rows[i]["consumption_kwh"] = round(total, 3)
    from .heat_pump_source_allocation import apply_registered_allocation

    # Only identical whole-unit meter scope may use the shared allocation.
    # Classified split circuits retain measured consumption and disclose the
    # absence of equivalent synchronized source evidence.
    dea = core.device_energy_attribution
    snapshot = (dea.last if dea.cache_is_fresh() else await dea.async_refresh()) if equivalent else {}
    whole_ids = {str(d.get("id")): str(d.get("energy_entity") or "") for d in devices}
    device_rows = {str(d.get("id")): d for d in snapshot.get("devices", [])}
    allocation_diagnostics = {}
    for row in rows:
        bucket = "billing:" + row["month"]
        matches = [(device_rows.get(key, {}).get("periods") or {}).get(bucket) for key in whole_ids]
        if not equivalent or any(not item or item.get("energy_entity") != entity
                                 for item, entity in zip(matches, whole_ids.values())):
            matches = []
        if matches and all(item.get("energy_coverage") == "period_total" for item in matches):
            row["consumption_kwh"] = round(sum(item["energy_kwh"] for item in matches), 3)
        if row["consumption_kwh"] is None:
            continue
        apply_registered_allocation(row, matches)
        allocation_diagnostics[row["month"]] = {"status": row["allocation_status"]}
    values = [r["consumption_kwh"] for r in rows if r["consumption_kwh"] is not None]
    total_consumption = sum(values)
    attributed = [r for r in rows if r.get("grid_share") is not None]
    complete = bool(values) and len(attributed) == len(values) and total_consumption > 0
    totals = {}
    if complete:
        for field in ("pv_share", "grid_share", "self_sufficiency", "battery_share", "unallocated_share"):
            totals[field] = round(sum(r["consumption_kwh"] * r[field] for r in attributed) / total_consumption, 1)
    elapsed = [row for index, row in enumerate(rows) if not row["future"]
               and (epoch is None or dt_util.as_utc(boundaries[index + 1]) > epoch)]
    from .heat_pump_source_allocation import monthly_cost_totals
    totals.update(monthly_cost_totals(elapsed))
    # Always expose a reason when cost cannot be populated. No tariff
    # amount is invented and monthly consumption remains independent.
    cost_diagnostics = [
        {"month": r.get("label"), "reason": r.get("cost_status") or
         ("Allocation evidence unavailable" if r.get("grid_share") is None
          else "Canonical Finance tariff unavailable")}
        for r in rows if r.get("consumption_kwh") is not None and r.get("cost") is None
    ]
    connection.send_result(msg["id"], {"rows": rows, "totals": totals, "total_kwh": round(total_consumption, 3) if values else None,
        "year_start": start_local.date().isoformat(),
        "currency": str((core.registry.data.get("sources", {}) or {}).get("tariffs", {}).get("currency") or "CHF").upper()[:4],
        "cost_diagnostics": cost_diagnostics,
        "allocation_diagnostics": allocation_diagnostics,
        "status": "Measured monthly Recorder consumption. Source shares use the Registered Device Economics hourly evidence for matching whole-unit meters. Covered costs are estimates."})


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/battery_day_history"})
@websocket_api.async_response
async def _websocket_battery_day_history(hass, connection, msg) -> None:
    """Return today's Recorder-backed Battery SOC and power history."""
    from datetime import timedelta
    from homeassistant.components.recorder import get_instance, history
    from homeassistant.components.recorder.util import session_scope
    from homeassistant.util import dt as dt_util
    core = hass.data.get(DOMAIN, {}).get("core")
    if core is None:
        connection.send_error(msg["id"], "not_ready", "AION EMS is not ready"); return
    summary = core.energy_mapping.summary(); mappings = summary.get("mappings", {}) or {}; options = summary.get("mapping_options", {}) or {}
    ids_by_key = {"soc": str(mappings.get("battery_soc") or "").strip(), "power": str(mappings.get("battery_power") or "").strip(), "charge": str(mappings.get("battery_charge_power") or "").strip(), "discharge": str(mappings.get("battery_discharge_power") or "").strip()}
    ids = list(dict.fromkeys(v for v in ids_by_key.values() if v))
    if not ids:
        connection.send_result(msg["id"], {"series": [], "mappings": ids_by_key, "options": options, "status": "No canonical Battery mapping"}); return
    now = dt_util.now(); start = dt_util.as_utc(dt_util.start_of_local_day(now)); end = dt_util.as_utc(now + timedelta(minutes=1))
    def query():
        with session_scope(hass=hass, read_only=True) as session:
            return history.get_significant_states_with_session(hass, session, start, end, ids, None, True, False, False, True)
    try: raw = await get_instance(hass).async_add_executor_job(query)
    except Exception as err:
        connection.send_error(msg["id"], "recorder_query_failed", str(err)); return
    rows = []
    for key, eid in ids_by_key.items():
        if not eid: continue
        current = hass.states.get(eid); current_unit = current.attributes.get("unit_of_measurement") if current else None
        for st in list((raw or {}).get(eid, []) or []):
            stamp = getattr(st, "last_changed", None) or getattr(st, "last_updated", None)
            if stamp is None: continue
            try: value = float(st.state)
            except (TypeError, ValueError): continue
            unit = st.attributes.get("unit_of_measurement") or current_unit
            if key != "soc":
                if str(unit or "").lower() == "kw": value *= 1000.0
                elif str(unit or "").lower() == "mw": value *= 1000000.0
            rows.append({"key": key, "entity_id": eid, "at": dt_util.as_utc(stamp).isoformat(), "value": value, "unit": unit})
    rows.sort(key=lambda x: x["at"])
    connection.send_result(msg["id"], {"series": rows, "mappings": ids_by_key, "options": options, "source": "Home Assistant Recorder", "date": dt_util.as_local(start).date().isoformat()})


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/solar_day_history"})
@websocket_api.async_response
async def _websocket_solar_day_history(hass, connection, msg) -> None:
    """Return today's Recorder-backed Solar power history from registered PV sources."""
    from datetime import timedelta
    from homeassistant.components.recorder import get_instance, history
    from homeassistant.components.recorder.util import session_scope
    from homeassistant.util import dt as dt_util

    core = hass.data.get(DOMAIN, {}).get("core")
    if core is None:
        connection.send_error(msg["id"], "not_ready", "AION EMS is not ready"); return
    mapping_summary = core.energy_mapping.summary()
    canonical_id = str((mapping_summary.get("mappings", {}) or {}).get("solar_power") or "").strip()
    ids = [canonical_id] if canonical_id else []
    if not ids:
        connection.send_result(msg["id"], {"series": [], "mappings": [], "status": "No canonical Inputs Solar power mapping"}); return

    now=dt_util.now(); start=dt_util.as_utc(dt_util.start_of_local_day(now)); end=dt_util.as_utc(now+timedelta(minutes=1))
    def query():
        with session_scope(hass=hass, read_only=True) as session:
            return history.get_significant_states_with_session(hass,session,start,end,ids,None,True,False,False,True)
    try: raw=await get_instance(hass).async_add_executor_job(query)
    except Exception as err:
        connection.send_error(msg["id"],"recorder_query_failed",str(err)); return

    rows=[]
    for eid in ids:
        current=hass.states.get(eid)
        current_unit=current.attributes.get("unit_of_measurement") if current is not None else None
        for st in list((raw or {}).get(eid,[]) or []):
            stamp=getattr(st,"last_changed",None) or getattr(st,"last_updated",None)
            if stamp is None: continue
            try: value=float(st.state)
            except (TypeError,ValueError): continue
            unit=st.attributes.get("unit_of_measurement") or current_unit
            if str(unit or "").lower()=="kw": value*=1000.0
            elif str(unit or "").lower()=="mw": value*=1000000.0
            rows.append({"entity_id":eid,"at":dt_util.as_utc(stamp).isoformat(),"value_w":max(0.0,value)})
    rows.sort(key=lambda x:x["at"])
    connection.send_result(msg["id"],{"series":rows,"mappings":ids,"source":"Home Assistant Recorder","date":dt_util.as_local(start).date().isoformat()})



@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/ev_charge_day_history"})
@websocket_api.async_response
async def _websocket_ev_charge_day_history(hass, connection, msg) -> None:
    """Return today's five-minute peak power samples for mapped chargers."""
    from datetime import timedelta
    from math import isfinite
    from homeassistant.components.recorder import get_instance, history
    from homeassistant.components.recorder.util import session_scope
    from homeassistant.util import dt as dt_util

    core = hass.data.get(DOMAIN, {}).get("core")
    if core is None:
        connection.send_error(msg["id"], "not_ready", "Zeus is not ready")
        return

    meters = {}
    for device in core.registry.data.get("devices", []):
        kind = str(device.get("type") or device.get("role") or device.get("category") or "")
        kind = kind.strip().lower().replace("-", "_").replace(" ", "_")
        entity_id = device.get("power_entity")
        if kind in {"ev_charger", "car_charger", "vehicle_charger"} and entity_id:
            meters[str(device["id"])] = entity_id

    now = dt_util.now()
    midnight = dt_util.start_of_local_day(now)
    start = dt_util.as_utc(midnight)
    end = dt_util.as_utc(dt_util.start_of_local_day(now + timedelta(days=1)))
    ids = list(dict.fromkeys(meters.values()))

    def query():
        with session_scope(hass=hass, read_only=True) as session:
            return history.get_significant_states_with_session(
                hass, session, start, dt_util.as_utc(now), ids, None, True, False, False, True
            )

    try:
        raw = await get_instance(hass).async_add_executor_job(query) if ids else {}
    except Exception:
        connection.send_error(msg["id"], "recorder_query_failed", "Charging history is unavailable")
        return

    series = {}
    scales = {"w": 1, "kw": 1000, "mw": 1000000}
    for entity_id in ids:
        current = hass.states.get(entity_id)
        unit = current.attributes.get("unit_of_measurement") if current else None
        samples = []
        for state in raw.get(entity_id, []):
            stamp = state.last_changed or state.last_updated
            if stamp is None:
                continue
            scale = scales.get(str(state.attributes.get("unit_of_measurement") or unit or "").lower())
            try:
                value = float(state.state) * scale if scale is not None else None
            except (TypeError, ValueError):
                value = None
            if value is not None and (not isfinite(value) or value < 0):
                value = None
            samples.append((max(0, (stamp - start).total_seconds()), value))
        # Keep transitions and gaps. Within each five-minute interval, keep
        # the first, peak, and last readings for each uninterrupted segment.
        rows = []
        bucket = []
        for sample in sorted(samples, key=lambda item: item[0]):
            if bucket and (sample[1] is None or sample[0] // 300 != bucket[0][0] // 300):
                rows.extend(sorted({bucket[0], max(bucket, key=lambda item: item[1]), bucket[-1]}))
                bucket = []
            if sample[1] is None:
                if not rows or rows[-1][1] is not None:
                    rows.append(sample)
            else:
                bucket.append(sample)
        if bucket:
            rows.extend(sorted({bucket[0], max(bucket, key=lambda item: item[1]), bucket[-1]}))
        series[entity_id] = rows

    connection.send_result(msg["id"], {
        "series": {device_id: series[entity_id] for device_id, entity_id in meters.items()},
        "seconds": (end - start).total_seconds(),
        "through": (dt_util.as_utc(now) - start).total_seconds(),
        "start": start.isoformat(),
    })


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/grid_day_history"})
@websocket_api.async_response
async def _websocket_grid_day_history(hass, connection, msg) -> None:
    """Return today's Recorder-backed Grid history from canonical Inputs mappings."""
    from datetime import timedelta
    from homeassistant.components.recorder import get_instance, history
    from homeassistant.components.recorder.util import session_scope
    from homeassistant.util import dt as dt_util

    core=hass.data.get(DOMAIN,{}).get("core")
    if core is None:
        connection.send_error(msg["id"],"not_ready","AION EMS is not ready"); return
    summary=core.energy_mapping.summary()
    mappings=summary.get("mappings",{}) or {}
    options=summary.get("mapping_options",{}) or {}
    grid_id=str(mappings.get("grid_power") or "").strip()
    import_id=str(mappings.get("grid_import_power") or "").strip()
    export_id=str(mappings.get("grid_export_power") or "").strip()
    house_id=str(mappings.get("house_power") or mappings.get("home_power") or "").strip()
    ids=list(dict.fromkeys(x for x in (grid_id,import_id,export_id,house_id) if x))
    if not ids:
        connection.send_result(msg["id"],{"series":[],"mappings":{},"status":"No canonical Grid power mapping"}); return

    now=dt_util.now();start=dt_util.as_utc(dt_util.start_of_local_day(now));end=dt_util.as_utc(now+timedelta(minutes=1))
    def query():
        with session_scope(hass=hass,read_only=True) as session:
            return history.get_significant_states_with_session(hass,session,start,end,ids,None,True,False,False,True)
    try: raw=await get_instance(hass).async_add_executor_job(query)
    except Exception as err:
        connection.send_error(msg["id"],"recorder_query_failed",str(err));return

    rows=[]
    for eid in ids:
        current=hass.states.get(eid); current_unit=current.attributes.get("unit_of_measurement") if current else None
        for st in list((raw or {}).get(eid,[]) or []):
            stamp=getattr(st,"last_changed",None) or getattr(st,"last_updated",None)
            if stamp is None:continue
            try:value=float(st.state)
            except (TypeError,ValueError):continue
            unit=st.attributes.get("unit_of_measurement") or current_unit
            if str(unit or "").lower()=="kw":value*=1000
            elif str(unit or "").lower()=="mw":value*=1000000
            rows.append({"entity_id":eid,"at":dt_util.as_utc(stamp).isoformat(),"value_w":value})
    rows.sort(key=lambda x:x["at"])
    connection.send_result(msg["id"],{"series":rows,"mappings":{"grid":grid_id,"import":import_id,"export":export_id,"house":house_id},"options":options,"source":"Home Assistant Recorder"})


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/forecast_v2_shadow_ablation"})
@websocket_api.async_response
async def _websocket_forecast_v2_shadow_ablation(hass, connection, msg) -> None:
    """Read-only stage ablation for tomorrow; not a forecast or a backtest."""
    from datetime import timedelta
    from homeassistant.util import dt as dt_util

    core = hass.data.get(DOMAIN, {}).get("core")
    if core is None:
        connection.send_error(msg["id"], "not_ready", "Zeus is not ready")
        return
    date = (dt_util.now() + timedelta(days=1)).date().isoformat()
    stages = (
        ("baseline", "v2_baseline_power_w"),
        ("after_cloud", "v2_after_cloud_before_condition_w"),
        ("after_condition", "v2_pre_guard_power_w"),
        ("after_legacy_ceiling", "v2_after_legacy_caps_w"),
        ("final_v2", "v2_solar_power_w"),
    )
    rows = []
    for hour in (core.forecast.summary() or {}).get("planning_hourly", []):
        stamp = str(hour.get("time") or "")
        if stamp[:10] != date:
            continue
        values = {name: (round(float(hour[key]), 2)
                         if isinstance(hour.get(key), (int, float)) else None)
                  for name, key in stages}
        rows.append({"time": stamp, "condition": hour.get("condition"),
                     "cloud_percent": hour.get("cloud_coverage"),
                     "weather_factor": hour.get("weather_factor"),
                     "stages_w": values})
    totals = {name: (round(sum(row["stages_w"][name] for row in rows) / 1000, 3)
                     if rows and all(row["stages_w"][name] is not None for row in rows)
                     else None)
              for name, _ in stages}
    def difference(a, b):
        return round(a - b, 3) if a is not None and b is not None else None
    connection.send_result(msg["id"], {
        "status": "ready" if rows else "unavailable",
        "target_date": date,
        "mode": "read_only_stage_ablation",
        "not_a_prediction": True,
        "warning": "Counterfactuals remove individual suppression stages without recomputing downstream logic. Not validated against actuals; do not use for controls.",
        "hour_count": len(rows),
        "stages_kwh": totals,
        "isolated_stage_effects_kwh": {
            "cloud_effect": difference(totals["after_cloud"], totals["baseline"]),
            "condition_effect": difference(totals["after_condition"], totals["after_cloud"]),
            "legacy_ceiling_effect": difference(totals["after_legacy_ceiling"], totals["after_condition"]),
            "remaining_guard_effect": difference(totals["final_v2"], totals["after_legacy_ceiling"]),
        },
        "counterfactuals_kwh": {
            "without_legacy_ceiling_stage": totals["after_condition"],
            "without_condition_stage": totals["after_cloud"],
            "without_cloud_or_condition_stages": totals["baseline"],
        },
        "hours": rows[:24],
        "production_applied": False,
        "control_permission": False,
    })


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/recorder_daily_evidence_audit",
    vol.Optional("days", default=21): vol.All(vol.Coerce(int), vol.Range(min=1, max=30)),
})
@websocket_api.require_admin
@websocket_api.async_response
async def _websocket_recorder_daily_evidence_audit(hass, connection, msg) -> None:
    """Read-only UTC-day Recorder availability and rejection audit."""
    from datetime import datetime, timedelta, timezone
    core = hass.data.get(DOMAIN, {}).get("core")
    if core is None:
        connection.send_error(msg["id"], "not_ready", "Zeus is not ready")
        return
    end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(days=msg["days"])
    evidence = await core.weather_history.async_preview_recorder_irradiance_pairs(start, end)
    connection.send_result(msg["id"], {
        "status": evidence.get("status"),
        "window_start_utc": start.isoformat(),
        "window_end_utc": end.isoformat(),
        "pv_entity": evidence.get("pv_entity"),
        "irradiance_entity": evidence.get("irradiance_entity"),
        "pair_count": evidence.get("pair_count", 0),
        "raw_state_counts": evidence.get("raw_state_counts"),
        "first_last_raw_utc": evidence.get("first_last_raw_utc"),
        "daily_audit": evidence.get("daily_audit", []),
        "error_type": evidence.get("error_type"),
        "production_applied": False,
        "control_permission": False,
    })


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/v21_historical_calibration_readiness",
    vol.Optional("days", default=21): vol.All(vol.Coerce(int), vol.Range(min=1, max=30)),
})
@websocket_api.require_admin
@websocket_api.async_response
async def _websocket_v21_historical_calibration_readiness(hass, connection, msg) -> None:
    """Read-only evidence readiness; never fit or apply a forecast model."""
    from datetime import datetime, timedelta, timezone
    from zoneinfo import ZoneInfo
    core = hass.data.get(DOMAIN, {}).get("core")
    if core is None:
        connection.send_error(msg["id"], "not_ready", "Zeus is not ready")
        return
    end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(days=msg["days"])
    evidence = await core.weather_history.async_preview_recorder_irradiance_pairs(start, end)
    pairs = evidence.get("pairs") or []
    local_tz = ZoneInfo(hass.config.time_zone)
    by_day = {}
    daylight = []
    for pair in pairs:
        stamp = datetime.fromisoformat(pair["hour_utc"])
        local_day = stamp.astimezone(local_tz).date().isoformat()
        row = by_day.setdefault(local_day, {"date_local": local_day, "pair_count": 0,
                                             "daylight_pair_count": 0})
        row["pair_count"] += 1
        if pair["irradiance_mean_w_m2"] >= 20:
            row["daylight_pair_count"] += 1
            daylight.append(pair)
    complete_days = sum(1 for row in by_day.values() if row["daylight_pair_count"] >= 6)
    readiness = ("candidate_evaluation_possible" if complete_days >= 7 and len(daylight) >= 50
                 else "insufficient_independent_daylight_evidence")
    connection.send_result(msg["id"], {
        "status": evidence.get("status"), "readiness": readiness,
        "window_start_utc": start.isoformat(), "window_end_utc": end.isoformat(),
        "pv_entity": evidence.get("pv_entity"),
        "irradiance_entity": evidence.get("irradiance_entity"),
        "pair_count": len(pairs), "daylight_pair_count": len(daylight),
        "days_with_6_daylight_pairs": complete_days,
        "daily_local": sorted(by_day.values(), key=lambda row: row["date_local"]),
        "daylight_definition": "measured_irradiance_at_least_20_W_m2_not_solar_horizon",
        "thresholds": {"minimum_daylight_pairs": 50, "minimum_days_with_6_daylight_pairs": 7},
        "raw_state_counts": evidence.get("raw_state_counts"),
        "note": "Readiness screening only; thresholds are preliminary, not statistical validation. No calibration coefficients, POA conversion, or kWh forecast are calculated.",
        "production_applied": False, "control_permission": False,
    })


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/east_west_geometry_preview",
    vol.Required("target_date"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def _websocket_east_west_geometry_preview(hass, connection, msg) -> None:
    """Read-only, uncalibrated East/West exposure diagnostic for this site.

    Uses the established geometry engine, NOT an invented GHI-to-POA factor.
    No weather-to-PV conversion is claimed, and no production state is changed.
    """
    from datetime import date
    from .knowledge_v2_pkg.forecast_v21_array_geometry import geometry_shadow, geometry_solar_diagnostics
    try:
        day = date.fromisoformat(msg["target_date"])
        if day.isoformat() != msg["target_date"]:
            raise ValueError("noncanonical date")
        if hass.config.latitude is None or hass.config.longitude is None:
            raise ValueError("site coordinates unavailable")
        result = geometry_shadow([
            {"name": "East", "capacity_kwp": 12.0, "azimuth_deg": 90.0, "tilt_deg": 33.0},
            {"name": "West", "capacity_kwp": 12.0, "azimuth_deg": 270.0, "tilt_deg": 33.0},
        ], day.isoformat(), hass.config.latitude, hass.config.longitude, hass.config.time_zone)
        if result.get("status") == "ready":
            result["solar_diagnostics"] = geometry_solar_diagnostics(
                result, day.isoformat(), hass.config.latitude, hass.config.longitude, hass.config.time_zone
            )
        result["geometry_source"] = "explicit_12kWp_east_12kWp_west_33deg_site_configuration"
        result["irradiance_calibrated"] = False
        result["production_applied"] = False
        result["control_permission"] = False
        connection.send_result(msg["id"], result)
    except (TypeError, ValueError) as exc:
        connection.send_error(msg["id"], "invalid_geometry_request", str(exc))


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/east_west_irradiance_evidence_preview",
    vol.Optional("target_date"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def _websocket_east_west_irradiance_evidence_preview(hass, connection, msg) -> None:
    """Read-only station irradiance evidence alongside array geometry.

    No GHI/POA conversion: station mounting and direct/diffuse split unknown.
    """
    from datetime import date, datetime
    from math import isfinite
    from .knowledge_v2_pkg.forecast_v21_array_geometry import geometry_shadow, geometry_solar_diagnostics

    entity_id = "sensor.ws2900_v2_02_03_solar_radiation"
    try:
        day_text = msg.get("target_date") or datetime.now().astimezone().date().isoformat()
        day = date.fromisoformat(day_text)
        if day.isoformat() != day_text:
            raise ValueError("noncanonical date")
        geometry = geometry_shadow([
            {"name": "East", "capacity_kwp": 12.0, "azimuth_deg": 90.0, "tilt_deg": 33.0},
            {"name": "West", "capacity_kwp": 12.0, "azimuth_deg": 270.0, "tilt_deg": 33.0},
        ], day_text, hass.config.latitude, hass.config.longitude, hass.config.time_zone)
        state = hass.states.get(entity_id)
        reading = None
        status = "entity_missing" if state is None else "unavailable"
        if state is not None:
            try:
                value = float(state.state)
                if isfinite(value) and 0 <= value <= 1500:
                    reading = value
                    status = "valid_instantaneous_reading"
                else:
                    status = "out_of_range"
            except (ValueError, TypeError, OverflowError):
                pass
        # A valid numerical state is not necessarily a fresh measurement.
        # Keep the original status field for backward compatibility.
        from datetime import timezone
        age_seconds = None
        freshness = "unknown"
        if state is not None and state.last_updated is not None:
            age_seconds = max(0, round((datetime.now(timezone.utc) - state.last_updated).total_seconds()))
            freshness = "fresh" if age_seconds <= 900 else "stale"
        connection.send_result(msg["id"], {
            "status": "ready" if geometry.get("status") == "ready" else "geometry_unavailable",
            "target_date": day_text,
            "station": {"entity_id": entity_id, "status": status,
                        "age_seconds": age_seconds, "freshness_15min": freshness,
                        "irradiance_w_m2": reading,
                        "unit": state.attributes.get("unit_of_measurement") if state else None,
                        "last_updated": state.last_updated.isoformat() if state else None,
                        "sensor_plane": "unverified", "measurement_type": "instantaneous_state_not_hourly_average"},
            "geometry": {"arrays": geometry.get("arrays"), "hourly": geometry.get("hourly"),
                         "solar_diagnostics": geometry_solar_diagnostics(
                             geometry, day_text, hass.config.latitude, hass.config.longitude,
                             hass.config.time_zone) if geometry.get("status") == "ready" else None},
            "irradiance_to_plane_of_array": "not_computed_sensor_plane_and_dni_dhi_unknown",
            "estimated_array_kwh": None, "forecast_kwh": None,
            "historical_hourly_irradiance": "not_requested",
            "production_applied": False, "control_permission": False,
            "note": "Diagnostic only. Current irradiance reading is not historical or forecast weather; no station-to-array conversion is inferred."
        })
    except (TypeError, ValueError) as exc:
        connection.send_error(msg["id"], "invalid_irradiance_preview", str(exc))


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/weather_conditioned_day_preview",
    vol.Required("target_date"): str,
    vol.Required("capacity_w"): vol.All(vol.Coerce(float), vol.Range(min=1, max=1000000)),
    vol.Optional("training_window_days", default=21): vol.All(vol.Coerce(int), vol.Range(min=7, max=30)),
})
@websocket_api.require_admin
@websocket_api.async_response
async def _websocket_weather_conditioned_day_preview(hass, connection, msg) -> None:
    """Read-only full local-day preview using forecast GHI and Recorder evidence."""
    from datetime import datetime, date, time, timedelta, timezone
    from zoneinfo import ZoneInfo
    from .engines.open_meteo_radiation import fetch_radiation
    from .weather_conditioned_baseline import candidate_from_irradiance

    core = hass.data.get(DOMAIN, {}).get("core")
    if core is None:
        connection.send_error(msg["id"], "not_ready", "Zeus is not ready")
        return
    try:
        target_day = date.fromisoformat(msg["target_date"])
        if target_day.isoformat() != msg["target_date"]:
            raise ValueError
        tz = ZoneInfo(hass.config.time_zone)
    except (ValueError, KeyError, TypeError):
        connection.send_error(msg["id"], "invalid_date", "Use YYYY-MM-DD and a valid site timezone")
        return
    start = datetime.combine(target_day, time.min, tzinfo=tz).astimezone(timezone.utc)
    stop = datetime.combine(target_day + timedelta(days=1), time.min, tzinfo=tz).astimezone(timezone.utc)
    # Read no future observations, and never include the target day in training.
    training_end = min(start, datetime.now(timezone.utc))
    training_window_days = msg["training_window_days"]
    evidence = await core.weather_history.async_preview_recorder_irradiance_pairs(
        training_end - timedelta(days=training_window_days), training_end)
    if evidence.get("status") != "ready":
        connection.send_result(msg["id"], {"status": "evidence_unavailable",
            "reason": evidence.get("status"), "production_applied": False,
            "control_permission": False})
        return
    # A local calendar day can overlap two UTC dates (and contain 23/25 hours).
    utc_dates = sorted({(start + timedelta(hours=h)).date().isoformat()
                        for h in range(int((stop-start).total_seconds() // 3600))})
    radiation = [await fetch_radiation(hass, day) for day in utc_dates]
    rows = {datetime.fromisoformat(r["time_utc"]).astimezone(timezone.utc): r
            for batch in radiation for r in batch.get("hours", [])}
    hours = []
    cursor = start
    while cursor < stop:
        row = rows.get(cursor)
        if row is None:
            result = {"status": "missing_forecast_irradiance", "candidate_w": None}
        else:
            result = candidate_from_irradiance(
                evidence.get("pairs") or [], target_hour_utc=cursor,
                forecast_irradiance_w_m2=row["shortwave_radiation_w_m2"],
                capacity_w=msg["capacity_w"], site_timezone=hass.config.time_zone)
            # At night a zero-irradiance forecast does not require daylight training.
            if row["shortwave_radiation_w_m2"] == 0:
                result = {"status": "night_zero", "candidate_w": 0.0}
        hours.append({"hour_utc": cursor.isoformat(),
            "local_hour": cursor.astimezone(tz).isoformat(),
            "forecast_irradiance_w_m2": row["shortwave_radiation_w_m2"] if row else None,
            "status": result["status"], "candidate_w": result.get("candidate_w"),
            "training_days": result.get("training_days", 0)})
        cursor += timedelta(hours=1)
    unresolved = [h for h in hours if h["candidate_w"] is None]
    connection.send_result(msg["id"], {
        "status": "candidate_available" if not unresolved else "insufficient_evidence",
        "target_date_local": target_day.isoformat(), "timezone": hass.config.time_zone,
        "hour_count": len(hours), "resolved_hours": len(hours)-len(unresolved),
        "unresolved_hours": len(unresolved),
        "candidate_kwh": round(sum(h["candidate_w"] for h in hours)/1000, 3) if not unresolved else None,
        "recorder_pair_count": evidence.get("pair_count", 0),
        "training_window_days": training_window_days,
        "daylight_hours_with_evidence": sum(1 for h in hours if h["forecast_irradiance_w_m2"] is not None and h["forecast_irradiance_w_m2"] > 0 and h["training_days"] > 0),
        "daylight_hours_meeting_threshold": sum(1 for h in hours if h["forecast_irradiance_w_m2"] is not None and h["forecast_irradiance_w_m2"] > 0 and h["candidate_w"] is not None),
        "radiation_sources": [r.get("source") for r in radiation],
        "radiation_statuses": [r.get("status") for r in radiation],
        "hours": hours, "production_applied": False, "control_permission": False,
        "warning": "Experimental GHI-to-PV estimate; horizontal irradiance is not plane-of-array irradiance. Not validated for east/west geometry or forecast accuracy. Missing hours never silently become zero."})


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/weather_conditioned_baseline_preview",
    vol.Required("target_hour_utc"): str,
    vol.Required("forecast_irradiance_w_m2"): vol.Coerce(float),
    vol.Required("capacity_w"): vol.All(vol.Coerce(float), vol.Range(min=1)),
})
@websocket_api.require_admin
@websocket_api.async_response
async def _websocket_weather_conditioned_baseline_preview(hass, connection, msg) -> None:
    """One-hour read-only baseline preview from verified Recorder observations."""
    from datetime import datetime, timedelta, timezone
    from .weather_conditioned_baseline import candidate_from_irradiance
    from homeassistant.util import dt as dt_util

    core = hass.data.get(DOMAIN, {}).get("core")
    if core is None:
        connection.send_error(msg["id"], "not_ready", "Zeus is not ready")
        return
    try:
        target = datetime.fromisoformat(msg["target_hour_utc"].replace("Z", "+00:00"))
        if target.tzinfo is None:
            raise ValueError("timezone required")
        target = target.astimezone(timezone.utc)
    except (ValueError, TypeError):
        connection.send_error(msg["id"], "invalid_target_hour", "Use an ISO timestamp with UTC offset")
        return
    # No future observations, and no retroactive target leakage.
    end = min(target, dt_util.utcnow().replace(tzinfo=timezone.utc))
    start = end - timedelta(days=7)
    evidence = await core.weather_history.async_preview_recorder_irradiance_pairs(start, end)
    if evidence.get("status") != "ready":
        connection.send_result(msg["id"], {
            "status": "evidence_unavailable",
            "reason": evidence.get("status"),
            "production_applied": False, "control_permission": False,
        })
        return
    result = candidate_from_irradiance(
        evidence.get("pairs") or [],
        target_hour_utc=target,
        forecast_irradiance_w_m2=msg["forecast_irradiance_w_m2"],
        capacity_w=msg["capacity_w"],
        site_timezone=hass.config.time_zone,
    )
    result.update({
        "target_hour_utc": target.isoformat(),
        "evidence_window_days": 7,
        "recorder_pair_count": evidence.get("pair_count"),
        "forecast_irradiance_source": "explicit_diagnostic_input",
        "note": "One-hour preview only; does not validate solar geometry, forecast accuracy, or production suitability.",
        "production_applied": False, "control_permission": False,
    })
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/recorder_hourly_weather_evidence",
    vol.Optional("days", default=2): vol.All(vol.Coerce(int), vol.Range(min=1, max=7)),
})
@websocket_api.require_admin
@websocket_api.async_response
async def _websocket_recorder_hourly_weather_evidence(hass, connection, msg) -> None:
    """Read-only historical PV/irradiance evidence, never a production forecast."""
    from datetime import timedelta
    from homeassistant.util import dt as dt_util

    core = hass.data.get(DOMAIN, {}).get("core")
    if core is None:
        connection.send_error(msg["id"], "not_ready", "Zeus is not ready")
        return
    end = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(days=msg["days"])
    result = await core.weather_history.async_preview_recorder_irradiance_pairs(start, end)
    result["window_start_utc"] = start.isoformat()
    result["window_end_utc"] = end.isoformat()
    result["production_applied"] = False
    result["control_permission"] = False
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/forecast_v2_cloud_shadow"})
@websocket_api.async_response
async def _websocket_forecast_v2_cloud_shadow(hass, connection, msg) -> None:
    """Read-only comparison; no production or control mutations."""
    from datetime import timedelta
    from homeassistant.util import dt as dt_util

    core = hass.data.get(DOMAIN, {}).get("core")
    if core is None:
        connection.send_error(msg["id"], "not_ready", "Zeus is not ready")
        return
    target = (dt_util.now() + timedelta(days=1)).date().isoformat()
    hours = []
    for item in (core.forecast.summary() or {}).get("planning_hourly", []):
        stamp = str(item.get("time") or "")
        if stamp[:10] != target:
            continue
        hours.append({
            "time": stamp,
            "cloud_percent": item.get("cloud_coverage"),
            "condition": item.get("condition"),
            "baseline_w": item.get("v2_baseline_power_w"),
            "a_current_v2_w": item.get("v2_solar_power_w"),
            "b_reduced_cloud_w": item.get("v230_reduced_cloud_w"),
            "c_weather_normalized_baseline_w": None,
        })
    def total(field):
        values = [r.get(field) for r in hours]
        if not values or any(not isinstance(v, (int, float)) for v in values):
            return None
        return round(sum(values) / 1000.0, 3)
    connection.send_result(msg["id"], {
        "status": "ready" if hours else "unavailable",
        "target_date": target,
        "mode": "read_only_cloud_hypothesis",
        "not_a_prediction": True,
        "models": {
            "a_current_v2_kwh": total("a_current_v2_w"),
            "b_reduced_cloud_kwh": total("b_reduced_cloud_w"),
            "c_weather_normalized_baseline_kwh": None,
        },
        "b_method": "Recomputed weaker cloud factor (1-cloud_percent/300) with original adverse-condition, Legacy, persistent-overcast and PV capacity guards.",
        "c_status": "unavailable: historical weather normalization requires verified aligned hourly historical weather evidence",
        "warning": "B is uncalibrated; C is unavailable, not zero. Tomorrow's live preview is not a frozen backtest.",
        "hours": hours[:24],
        "production_applied": False,
        "control_permission": False,
    })


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/forecast_v2_hourly_diagnostics"})
@websocket_api.async_response
async def _websocket_forecast_v2_hourly_diagnostics(hass, connection, msg) -> None:
    """Read-only, correctly labeled V2 versus Legacy forecast audit for tomorrow."""
    from datetime import timedelta, timezone
    from homeassistant.util import dt as dt_util
    from astral import Observer
    from astral.sun import sun as astral_sun

    core = hass.data.get(DOMAIN, {}).get("core")
    if core is None:
        connection.send_error(msg["id"], "not_ready", "Zeus is not ready")
        return
    tomorrow_date = (dt_util.now() + timedelta(days=1)).date()
    tomorrow = tomorrow_date.isoformat()
    try:
        observer = Observer(latitude=float(hass.config.latitude),
                            longitude=float(hass.config.longitude),
                            elevation=float(hass.config.elevation or 0))
        events = astral_sun(observer, date=tomorrow_date, tzinfo=timezone.utc)
        sunrise, sunset = events["sunrise"], events["sunset"]
    except (ValueError, TypeError, KeyError, OverflowError):
        sunrise = sunset = None

    rows = []
    for row in (core.forecast.summary() or {}).get("planning_hourly", []):
        stamp = str(row.get("time") or "")
        if stamp[:10] != tomorrow:
            continue
        legacy_baseline = row.get("baseline_solar_power_w")
        v2_baseline = row.get("v2_baseline_power_w")
        pre_guard = row.get("v2_pre_guard_power_w")
        after_caps = row.get("v2_after_legacy_caps_w")
        final = row.get("v2_solar_power_w")
        daylight_fraction = None
        if sunrise is not None and sunset is not None:
            try:
                start = dt_util.as_utc(dt_util.parse_datetime(stamp))
                end = start + timedelta(hours=1)
                daylight_fraction = round(min(1.0, max(0.0,
                    (min(end, sunset) - max(start, sunrise)).total_seconds() / 3600.0)), 4)
            except (TypeError, ValueError, OverflowError):
                pass
        def delta(before, after):
            if isinstance(before, (int, float)) and isinstance(after, (int, float)):
                return round(float(after) - float(before), 1)
            return None
        rows.append({
            "time": stamp,
            "condition": row.get("condition"),
            "baseline_w": legacy_baseline,  # backward-compatible, NOT V2 baseline
            "legacy_historical_baseline_w": legacy_baseline,
            "v2_reconciled_baseline_w": v2_baseline,
            "legacy_w": row.get("legacy_solar_power_w"),
            "v2_w": final,
            "final_w": row.get("solar_power_w"),
            "baseline_days": row.get("v2_baseline_days"),
            "cloud_factor": row.get("v2_cloud_factor"),
            "cloud_percent": row.get("cloud_coverage"),
            "weather_factor": row.get("weather_factor"),
            "weather_applied": row.get("weather_forecast_applied"),
            "pre_guard_w": pre_guard,
            "after_cloud_before_condition_w": row.get("v2_after_cloud_before_condition_w"),
            "after_condition_before_caps_w": row.get("v2_after_condition_before_caps_w"),
            "after_legacy_caps_w": after_caps,
            "cloud_and_condition_delta_w": delta(v2_baseline, pre_guard),
            "legacy_ceiling_delta_w": delta(pre_guard, after_caps),
            "remaining_guards_delta_w": delta(after_caps, final),
            "daylight_fraction": daylight_fraction,
            "legacy_baseline_outside_daylight": bool(daylight_fraction == 0 and isinstance(legacy_baseline, (int, float)) and legacy_baseline > 50),
            "fallback_reason": row.get("v2_fallback_reason"),
            "guards": row.get("v2_guard_reasons") or [],
        })
    def sum_kwh(field):
        return round(sum(float(r[field]) for r in rows
                         if isinstance(r.get(field), (int, float))) / 1000.0, 3)
    connection.send_result(msg["id"], {
        "date": tomorrow,
        "status": "ready" if rows else "unavailable",
        "note": "baseline_w is the Legacy historical average; compare V2 against v2_reconciled_baseline_w. All values are read-only diagnostics; no production forecast changes.",
        "daily_totals_kwh": {
            "legacy_historical_baseline": sum_kwh("legacy_historical_baseline_w"),
            "v2_reconciled_baseline": sum_kwh("v2_reconciled_baseline_w"),
            "legacy_forecast": sum_kwh("legacy_w"),
            "v2_forecast": sum_kwh("v2_w"),
            "cloud_and_condition_delta": sum_kwh("cloud_and_condition_delta_w"),
            "legacy_ceiling_delta": sum_kwh("legacy_ceiling_delta_w"),
            "remaining_guards_delta": sum_kwh("remaining_guards_delta_w"),
        },
        "nighttime_legacy_baseline_hours": [r["time"] for r in rows if r["legacy_baseline_outside_daylight"]],
        "hours": rows[:24],
    })


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/open_meteo_radiation_shadow"})
@websocket_api.async_response
async def _websocket_open_meteo_radiation_shadow(hass, connection, msg) -> None:
    """Return independent Open-Meteo radiation for comparison only."""
    from datetime import timedelta
    from homeassistant.util import dt as dt_util
    from .engines.open_meteo_radiation import fetch_radiation
    tomorrow = (dt_util.now() + timedelta(days=1)).date().isoformat()
    evidence = await fetch_radiation(hass, tomorrow)
    connection.send_result(msg["id"], {"date": tomorrow, **evidence,
        "production_applied": False, "control_permission": False})


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/radiation_pv_shadow"})
@websocket_api.async_response
async def _websocket_radiation_pv_shadow(hass, connection, msg) -> None:
    """Read-only experimental Open-Meteo irradiance -> PV energy comparison."""
    from datetime import timedelta
    from homeassistant.components.recorder import get_instance, history
    from homeassistant.components.recorder.util import session_scope
    from homeassistant.util import dt as dt_util
    from .engines.open_meteo_radiation import fetch_radiation
    from .engines.radiation_pv_shadow import estimate_radiation_pv
    result = await _async_radiation_shadow_result(hass)
    connection.send_result(msg["id"], result)


async def _async_radiation_shadow_result(hass, target_date=None):
    """Shared read-only calculation for UI and scheduled forward capture."""
    from datetime import timedelta
    from homeassistant.util import dt as dt_util
    from homeassistant.components.recorder import get_instance, history
    from homeassistant.components.recorder.util import session_scope
    from .engines.open_meteo_radiation import fetch_radiation
    from .engines.radiation_pv_shadow import estimate_radiation_pv
    core = hass.data.get(DOMAIN, {}).get("core")
    if core is None:
        return {"status":"not_ready","production_applied":False}
    station = (core.registry.data.get("sources") or {}).get("local_weather_station") or {}
    irr = str((station.get("entities") or {}).get("solar_radiation") or "").strip()
    pv = str(core.energy_mapping.mappings.get("solar_power") or "").strip()
    if not station.get("enabled") or not irr or not pv or irr == pv:
        return {"status":"missing_mapped_sources","production_applied":False}
    tomorrow=target_date or (dt_util.now()+timedelta(days=1)).date().isoformat()
    radiation=await fetch_radiation(hass,tomorrow)
    if radiation.get("status")!="available":
        return {"date":tomorrow,"status":"radiation_unavailable",
                "radiation_status":radiation.get("status"),"production_applied":False}
    now=dt_util.utcnow()
    def query():
        with session_scope(hass=hass,read_only=True) as session:
            return history.get_significant_states_with_session(
                hass,session,now-timedelta(days=21),now,[irr,pv],None,False,False,False,True)
    try:
        raw=await get_instance(hass).async_add_executor_job(query)
    except Exception:
        return {"date":tomorrow,"status":"recorder_unavailable","production_applied":False}
    # Use the same 30-minute grouping and unit fallback as Local Irradiance Learning.
    bins={}
    raw_counts={"irradiance":0,"solar":0}
    accepted_counts={"irradiance":0,"solar":0}
    rejected_counts={"irradiance":0,"solar":0}
    for key,eid in (("irradiance",irr),("solar",pv)):
        states=(raw or {}).get(eid,[]) or []
        raw_counts[key]=len(states)
        current=hass.states.get(eid)
        fallback_unit=str(current.attributes.get("unit_of_measurement") or "").strip() if current else ""
        for state in states:
            try:
                value=float(state.state)
                unit=str(state.attributes.get("unit_of_measurement") or fallback_unit).strip()
                if key=="irradiance":
                    if unit not in ("W/m²","W/m2"): raise ValueError("irradiance unit")
                elif unit=="kW": value*=1000
                elif unit!="W": raise ValueError("power unit")
                if not 0<=value<100000: raise ValueError("out of range")
                stamp=getattr(state,"last_updated",None) or getattr(state,"last_changed",None)
                if stamp is None: raise ValueError("no timestamp")
                utc=dt_util.as_utc(stamp)
                bucket=utc.replace(minute=(utc.minute//30)*30,second=0,microsecond=0)
                bins.setdefault(bucket,{}).setdefault(key,[]).append(value)
                accepted_counts[key]+=1
            except (ValueError,TypeError,OverflowError):
                rejected_counts[key]+=1
    paired_buckets=sum(bool(r.get("irradiance") and r.get("solar")) for r in bins.values())
    samples=[]
    for stamp,row in sorted(bins.items()):
        if not row.get("irradiance") or not row.get("solar"): continue
        irr_value=sum(row["irradiance"])/len(row["irradiance"])
        pv_value=sum(row["solar"])/len(row["solar"])
        samples.append((dt_util.as_local(stamp),irr_value,pv_value))
    daylight_samples=[r for r in samples if 50<=r[1]<=1500]
    daylight_by_day={}
    for stamp,_,_ in daylight_samples:
        key=stamp.date().isoformat()
        daylight_by_day[key]=daylight_by_day.get(key,0)+1
    evidence_diagnostic={
        "recorder_window_days":21,
        "raw_recorder_rows":raw_counts,
        "accepted_recorder_rows":accepted_counts,
        "rejected_recorder_rows":rejected_counts,
        "paired_30min_buckets":paired_buckets,
        "paired_daylight_intervals":len(daylight_samples),
        "daylight_intervals_by_day":daylight_by_day,
        "days_with_four_daylight_intervals":sum(n>=4 for n in daylight_by_day.values()),
        "training_policy":{"min_daylight_intervals_per_day":4,"min_training_days":3,
                           "min_training_buckets":24,"min_each_half_buckets":8},
    }
    from .engines.radiation_pv_shadow import threshold_evidence_sensitivity
    threshold_audit=threshold_evidence_sensitivity(samples)
    result=estimate_radiation_pv(samples,radiation["hours"],local_timezone=hass.config.time_zone,min_irradiance_w_m2=30)
    from .engines.radiation_hourly_shadow import estimate_hourly_radiation_shadow
    hourly_shadow=estimate_hourly_radiation_shadow(samples,radiation["hours"],target_date=tomorrow,local_timezone=hass.config.time_zone)
    return {"date":tomorrow,"source_irradiance":irr,"source_pv":pv,
            "radiation_status":radiation["status"],"evidence_diagnostic":evidence_diagnostic,"threshold_sensitivity":threshold_audit,"hourly_transfer_shadow":hourly_shadow,**result}


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/radiation_forward_evidence"})
@websocket_api.async_response
async def _websocket_radiation_forward_evidence(hass, connection, msg) -> None:
    """Read-only frozen radiation forecast evidence and completed-day scores."""
    from .engines.radiation_forward_evidence import async_read_radiation_evidence
    connection.send_result(msg["id"], await async_read_radiation_evidence(hass))


async def _async_register_frontend(hass: HomeAssistant, version: str) -> None:
    """Serve and register the Device Manager as a native Home Assistant panel."""
    if not hass.data.get(_FRONTEND_REGISTERED):
        frontend_file = Path(__file__).parent / "frontend" / "device_manager.js"
        await hass.http.async_register_static_paths(
            [StaticPathConfig(_FRONTEND_URL, str(frontend_file), False)]
        )
        hass.data[_FRONTEND_REGISTERED] = True

    await async_register_panel(
        hass,
        frontend_url_path=ENERGY_FLOW_PANEL_URL_PATH,
        webcomponent_name="aion-ems-zeus-dashboard",
        sidebar_title="AION EMS Zeus",
        sidebar_icon="mdi:lightning-bolt",
        module_url=f"{_FRONTEND_URL}?v={version}&rev=day-live-separated-flow",
        config={"version": version, "domain": DOMAIN},
        require_admin=False,
    )

    await async_register_panel(
        hass,
        frontend_url_path=FORECAST_LAB_PANEL_URL_PATH,
        webcomponent_name="aion-ems-zeus-dashboard",
        sidebar_title=None,
        sidebar_icon=None,
        module_url=f"{_FRONTEND_URL}?v={version}&rev=day-live-separated-flow",
        config={"version": version, "domain": DOMAIN, "forecast_lab": True},
        require_admin=True,
    )

    # Dedicated 24-inch command-center panel. It intentionally has no sidebar
    # title/icon so Home Assistant does not add a second normal navigation item.
    await async_register_panel(
        hass,
        frontend_url_path=COMMAND_CENTER_PANEL_URL_PATH,
        webcomponent_name="aion-ems-zeus-command-center",
        sidebar_title=None,
        sidebar_icon=None,
        module_url=f"{_FRONTEND_URL}?v={version}&rev=day-live-separated-flow",
        config={"version": version, "domain": DOMAIN, "dedicated_kiosk": True},
        require_admin=False,
    )

    # Full-screen Energy Flow Kiosk 3. The Interface launcher also supports
    # in-place fullscreen, while this panel provides a direct kiosk URL.
    await async_register_panel(
        hass,
        frontend_url_path=KIOSK3_PANEL_URL_PATH,
        webcomponent_name="aion-ems-zeus-kiosk3",
        sidebar_title=None,
        sidebar_icon=None,
        module_url=f"{_FRONTEND_URL}?v={version}&rev=day-live-separated-flow",
        config={"version": version, "domain": DOMAIN, "dedicated_kiosk": True},
        require_admin=False,
    )



@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/climate_schedules"})
@websocket_api.async_response
async def _websocket_climate_schedules(hass, connection, msg):
    manager = hass.data.get(DOMAIN, {}).get("climate_schedule_manager")
    connection.send_result(msg["id"], manager.schedules if manager else {})

@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/climate_control"})
@websocket_api.async_response
async def _websocket_climate_control(hass, connection, msg):
    manager = hass.data.get(DOMAIN, {}).get("climate_schedule_manager")
    if manager is None:
        connection.send_error(msg["id"], "not_ready", "Climate scheduler unavailable")
        return
    connection.send_result(msg["id"], manager.control_permissions)

@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/set_climate_control", vol.Required("entity_id"): str, vol.Required("allowed"): bool})
@websocket_api.require_admin
@websocket_api.async_response
async def _websocket_set_climate_control(hass, connection, msg):
    manager = hass.data.get(DOMAIN, {}).get("climate_schedule_manager")
    if manager is None:
        connection.send_error(msg["id"], "not_ready", "Climate scheduler unavailable")
        return
    try:
        result = await manager.async_set_control(msg["entity_id"], msg["allowed"])
    except ValueError as exc:
        connection.send_error(msg["id"], "invalid_entity", str(exc))
        return
    except (OSError, ClimateStorageError):
        _LOGGER.exception("Climate control permission could not be written")
        connection.send_error(msg["id"], "storage_error", "Climate control permission could not be written to Home Assistant storage")
        return
    connection.send_result(msg["id"], result)

@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/save_climate_schedule", vol.Required("entity_id"): str, vol.Required("enabled"): bool, vol.Required("days"): list, vol.Required("slots"): list})
@websocket_api.async_response
async def _websocket_save_climate_schedule(hass, connection, msg):
    if not connection.user.is_admin:
        connection.send_error(msg["id"], "unauthorized", "Admin access required")
        return
    manager = hass.data.get(DOMAIN, {}).get("climate_schedule_manager")
    if manager is None:
        connection.send_error(msg["id"], "not_ready", "Climate scheduler unavailable")
        return
    try:
        result = await manager.async_save(msg["entity_id"], msg["enabled"], msg["days"], msg["slots"])
    except (ValueError, TypeError, OverflowError) as exc:
        connection.send_error(msg["id"], "invalid_schedule", str(exc))
        return
    except (OSError, ClimateStorageError):
        _LOGGER.exception("Climate schedule could not be written")
        connection.send_error(msg["id"], "storage_error", "Climate schedule could not be written to Home Assistant storage")
        return
    connection.send_result(msg["id"], result)

@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/climate_visibility"})
@websocket_api.async_response
async def _websocket_climate_visibility(hass, connection, msg):
    manager = hass.data.get(DOMAIN, {}).get("climate_schedule_manager")
    if manager is None:
        connection.send_error(msg["id"], "not_ready", "Climate visibility unavailable")
        return
    hidden = manager.hidden_entities
    if not connection.user.is_admin:
        from homeassistant.auth.permissions.const import POLICY_READ
        hidden = {
            entity_id for entity_id in hidden
            if connection.user.permissions.check_entity(entity_id, POLICY_READ)
        }
    connection.send_result(msg["id"], sorted(hidden))


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/set_climate_visibility",
    vol.Required("entity_id"): str,
    vol.Required("hidden"): bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def _websocket_set_climate_visibility(hass, connection, msg):
    manager = hass.data.get(DOMAIN, {}).get("climate_schedule_manager")
    if manager is None:
        connection.send_error(msg["id"], "not_ready", "Climate visibility unavailable")
        return
    try:
        hidden = await manager.async_set_hidden(msg["entity_id"], msg["hidden"])
    except ValueError as exc:
        connection.send_error(msg["id"], "invalid_entity", str(exc))
        return
    connection.send_result(msg["id"], hidden)


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/forecast_v3_day_data",
    vol.Required("date"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def _websocket_forecast_v3_day_data(hass, connection, msg):
    from .v3_shadow_day_export import parse_day

    try:
        day = parse_day(msg["date"])
    except ValueError:
        connection.send_error(msg["id"], "invalid_date", "Choose a valid calendar date")
        return
    core = hass.data.get(DOMAIN, {}).get("core")
    sensor = getattr(core, "v3_shadow_sensor", None)
    if sensor is None:
        connection.send_error(msg["id"], "not_ready", "Forecast V3 Lab is not ready")
        return
    data = sensor.day_export(day)
    if data is None:
        connection.send_error(msg["id"], "no_data", "No V3 day data is available for this date")
        return
    from .v3_physical_weather import enrich
    await enrich(hass, core, data)
    connection.send_result(msg["id"], data)


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/forecast_v3_lab_data"})
@websocket_api.require_admin
@websocket_api.async_response
async def _websocket_forecast_v3_lab_data(hass, connection, msg):
    """Read cached display data only; no forecast refresh or archive writes."""
    core = hass.data.get(DOMAIN, {}).get("core")
    sensor = getattr(core, "v3_shadow_sensor", None)
    if sensor is None or not sensor._lab_payload:
        connection.send_error(msg["id"], "not_ready", "Forecast V3 Lab is not ready")
        return
    connection.send_result(msg["id"], sensor._lab_payload)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up AION EMS from a config entry."""
    from .adaptive_shadow.secure_lifecycle import SecureLifecycle
    registry = hass.data.setdefault(DOMAIN, {}).setdefault("adaptive_shadow_registry", SecureLifecycle())
    if registry.contains(entry.entry_id):
        return False
    core = AionCore(hass, entry)
    await core.async_setup()

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = core
    hass.data[DOMAIN]["core"] = core

    manager = hass.data[DOMAIN].get("climate_schedule_manager")
    if manager is None:
        manager = ClimateScheduleManager(hass)
        hass.data[DOMAIN]["climate_schedule_manager"] = manager
        await manager.async_start()
    await async_setup_services(hass)
    from .engines.radiation_forward_evidence import async_start_radiation_evidence
    await async_start_radiation_evidence(hass, entry, _async_radiation_shadow_result)

    if not hass.data.get(_WEBSOCKET_REGISTERED):
        from .gas_integration import gas_history
        websocket_api.async_register_command(hass, gas_history)
        websocket_api.async_register_command(hass, _websocket_climate_schedules)
        websocket_api.async_register_command(hass, _websocket_climate_control)
        websocket_api.async_register_command(hass, _websocket_set_climate_control)
        websocket_api.async_register_command(hass, _websocket_climate_visibility)
        websocket_api.async_register_command(hass, _websocket_set_climate_visibility)
        websocket_api.async_register_command(hass, _websocket_forecast_v3_day_data)
        websocket_api.async_register_command(hass, _websocket_forecast_v3_lab_data)
        websocket_api.async_register_command(hass, _websocket_save_climate_schedule)
        websocket_api.async_register_command(hass, _websocket_device_energy_attribution)
        websocket_api.async_register_command(hass, _websocket_security_scan)
        websocket_api.async_register_command(hass, _websocket_ha_energy_import_preview)
        websocket_api.async_register_command(hass, _websocket_export_configuration)
        websocket_api.async_register_command(hass, _websocket_restore_configuration)
        websocket_api.async_register_command(hass, _websocket_entity_authority_recorder_evidence)
        websocket_api.async_register_command(hass, _websocket_solar_irradiance_learning)
        websocket_api.async_register_command(hass, _websocket_forecast_v2_hourly_diagnostics)
        websocket_api.async_register_command(hass, _websocket_forecast_v2_shadow_ablation)
        websocket_api.async_register_command(hass, _websocket_forecast_v2_cloud_shadow)
        websocket_api.async_register_command(hass, _websocket_recorder_hourly_weather_evidence)
        websocket_api.async_register_command(hass, _websocket_recorder_daily_evidence_audit)
        websocket_api.async_register_command(hass, _websocket_v21_historical_calibration_readiness)
        websocket_api.async_register_command(hass, _websocket_weather_conditioned_baseline_preview)
        websocket_api.async_register_command(hass, _websocket_weather_conditioned_day_preview)
        websocket_api.async_register_command(hass, _websocket_east_west_geometry_preview)
        websocket_api.async_register_command(hass, _websocket_east_west_irradiance_evidence_preview)
        websocket_api.async_register_command(hass, _websocket_open_meteo_radiation_shadow)
        websocket_api.async_register_command(hass, _websocket_radiation_pv_shadow)
        websocket_api.async_register_command(hass, _websocket_radiation_forward_evidence)
        websocket_api.async_register_command(hass, _websocket_solar_irradiance_daily_calibration)
        websocket_api.async_register_command(hass, _websocket_heat_pump_day_history)
        websocket_api.async_register_command(hass, _websocket_heat_pump_monthly_energy)
        websocket_api.async_register_command(hass, _websocket_solar_day_history)
        websocket_api.async_register_command(hass, _websocket_grid_day_history)
        websocket_api.async_register_command(hass, _websocket_ev_charge_day_history)
        websocket_api.async_register_command(hass, _websocket_battery_day_history)
        hass.data[_WEBSOCKET_REGISTERED] = True
    await _async_register_frontend(hass, core.version)
    from .graph_data import register_graph_resources
    await register_graph_resources(hass)
    core.event_bus.publish(
        "DeviceManagerFrontendRegistered",
        "AION EMS",
        {"panel": ENERGY_FLOW_PANEL_URL_PATH, "sidebar_hidden": False, "sidebar_title": "AION EMS Zeus", "settings_embedded": True, "module_url": _FRONTEND_URL, "version": core.version},
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Heavy Recorder/history, weather/network and intelligence warm-up must not
    # hold Home Assistant's config-entry startup open.  ConfigEntry background
    # tasks are excluded from HA startup blocking and are cancelled on unload.
    entry.async_create_background_task(
        hass,
        core.async_finish_setup(),
        f"{DOMAIN} background warm-up",
        eager_start=False,
    )
    registry.register(entry.entry_id)
    from .adaptive_shadow.native_lifecycle import revoke_shadow
    from .adaptive_shadow.native_authority import configure_native_entry

    from copy import deepcopy

    configured_options = deepcopy(dict(entry.options))

    async def _adaptive_options_changed(_hass, updated_entry):
        if dict(updated_entry.options) == configured_options:
            return
        await revoke_shadow(registry, updated_entry.entry_id)
        _hass.config_entries.async_schedule_reload(updated_entry.entry_id)

    entry.async_on_unload(entry.add_update_listener(_adaptive_options_changed))

    async def activate_shadow():
        await configure_native_entry(registry, hass, core, entry)
        if sensor := getattr(core, "official_forecast_sensor", None):
            sensor.async_write_ha_state()
            sensor.schedule_provisional_refresh()

    await activate_shadow()
    from collections.abc import Mapping
    from .adaptive_shadow.native_extract import KEY
    from .adaptive_shadow.native_mapping import pv_reading_issue

    retryable = ("shadow_pv_unavailable", "shadow_pv_invalid_reading")
    options = configured_options.get(KEY)
    if (isinstance(options, Mapping) and options.get("provisional_enabled") is True
            and getattr(core, "shadow_startup_issue", None) in retryable):
        from homeassistant.helpers.event import async_track_state_change_event

        activation_task = None

        @callback
        def retry_when_pv_available(event=None):
            nonlocal activation_task
            source = options["pv_source"]
            state = hass.states.get(source) if event is None else event.data.get("new_state")
            if (pv_reading_issue(state) is not None
                    or entry.state not in (ConfigEntryState.SETUP_IN_PROGRESS, ConfigEntryState.LOADED)
                    or dict(entry.options) != configured_options or not registry.contains(entry.entry_id)
                    or registry.active(entry.entry_id) is not None
                    or getattr(core, "shadow_startup_issue", None) not in retryable
                    or (activation_task is not None and not activation_task.done())):
                return
            activation_task = entry.async_create_background_task(
                hass, activate_shadow(), f"{DOMAIN} wait for mapped PV sensor", eager_start=False)

        entry.async_on_unload(async_track_state_change_event(hass, [options["pv_source"]], retry_when_pv_available))
        retry_when_pv_available()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload AION EMS without deleting persistent user data."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unload_ok:
        return False

    registry = hass.data.get(DOMAIN, {}).get("adaptive_shadow_registry")
    if registry is not None:
        await registry.close(entry.entry_id)
        if not registry:
            hass.data[DOMAIN].pop("adaptive_shadow_registry", None)

    from .engines.radiation_forward_evidence import async_stop_radiation_evidence
    await async_stop_radiation_evidence(hass, entry)
    manager = hass.data.get(DOMAIN, {}).pop("climate_schedule_manager", None)
    if manager:
        await manager.async_stop()
    lifecycle = LifecycleManager(hass)
    lifecycle.remove_panel()
    await async_unload_services(hass)

    core = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if core:
        await core.async_unload()

    hass.data.get(DOMAIN, {}).pop("core", None)
    if not hass.data.get(DOMAIN):
        hass.data.pop(DOMAIN, None)

    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove all AION EMS artifacts when the integration is uninstalled."""
    lifecycle = LifecycleManager(hass)
    await lifecycle.async_full_cleanup(entry.entry_id)
