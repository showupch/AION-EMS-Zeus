"""Read-only hourly Recorder statistics for the V3 research export."""
from datetime import timedelta, datetime, timezone
from math import isfinite
from .v3_shadow_day_export import array_layout

FIELDS = {'temperature': 'observed_temperature_c', 'wind_speed': 'observed_wind_speed_m_s'}

def normalize(kind, value, unit):
    if type(value) not in (int, float) or not isfinite(value):
        return None
    if kind == 'temperature':
        value = value if unit == '°C' else (value-32)*5/9 if unit == '°F' else None
        return round(value, 4) if value is not None and -90 <= value <= 70 else None
    scale = {'m/s': 1, 'km/h': 1/3.6, 'mph': .44704, 'kn': .514444}.get(unit)
    return round(value*scale, 4) if scale and 0 <= value*scale <= 100 else None

def attach(data, records, units, mapping, now, status):
    if data is None:
        return
    indexed = {}
    for kind, entity in mapping.items():
        by_hour = {}
        for row in records.get(entity, []):
            try:
                stamp = datetime.fromtimestamp(row['start'], timezone.utc) + timedelta(hours=1)
                if stamp > now or stamp.minute or stamp.second or stamp.microsecond:
                    continue
                value = normalize(kind, row.get('mean'), units.get(entity))
                by_hour[stamp] = None if stamp in by_hour else value
            except (ValueError, TypeError, KeyError, OverflowError, OSError):
                continue
        indexed[kind] = by_hour
    for report in (data, data.get('v3_only_capture')):
        if not isinstance(report, dict):
            continue
        for row in report['hours']:
            stamp = datetime.fromisoformat(row['hour_end_utc'])
            for kind, field in FIELDS.items():
                row[field] = indexed.get(kind, {}).get(stamp)
        report['physical_weather'] = {'status': status, 'source': 'recorder_hourly_statistics_mean',
            'coverage_seconds_verified': False, 'panel_temperature_estimated': False,
            'mapped': {k: k in mapping for k in FIELDS},
            'hours_available': {field: sum(r[field] is not None for r in report['hours']) for field in FIELDS.values()}}

def attach_energy(report, records, units, radiation, entities, now):
    if not isinstance(report, dict):
        return
    def index(entity, scales):
        result = {}
        for r in records.get(entity, []):
            try:
                stamp = datetime.fromtimestamp(r['start'], timezone.utc) + timedelta(hours=1)
                v = r.get('mean')
                scale = scales.get(units.get(entity))
                value = round(v * scale, 4) if scale and type(v) in (int, float) and isfinite(v) and v >= 0 else None
                result[stamp] = None if stamp in result else value
            except (ValueError, TypeError, KeyError, OverflowError, OSError):
                continue
        return result
    ghi = index(radiation, {'W/m²': 1, 'W/m2': 1, 'kW/m²': 1000})
    dc = [index(e, {'W': .001, 'kW': 1, 'MW': 1000}) for e in entities]
    for row in report['hours']:
        stamp = datetime.fromisoformat(row['hour_end_utc'])
        row['observed_ghi_source'] = 'existing_observation' if row['observed_ghi_wh_m2'] is not None else None
        if stamp <= now and row['observed_ghi_wh_m2'] is None and ghi.get(stamp) is not None:
            row['observed_ghi_wh_m2'] = ghi[stamp]
            row['observed_ghi_source'] = 'recorder_hourly_mean_estimate'
        for i, a in enumerate(row['arrays']):
            a['measured_dc_source'] = 'existing_observation' if a['measured_dc_kwh'] is not None else None
            if stamp <= now and a['measured_dc_kwh'] is None and i < len(dc) and dc[i].get(stamp) is not None:
                a['measured_dc_kwh'] = dc[i][stamp]
                a['measurement_coverage_seconds'] = None
                a['measured_dc_source'] = 'recorder_hourly_mean_estimate'
        values = [a['measured_dc_kwh'] for a in row['arrays']]
        row['measured_dc_kwh'] = round(sum(values), 4) if values and None not in values else None
    c = report['data_completeness']
    c['observed_ghi_hours'] = sum(r['observed_ghi_wh_m2'] is not None for r in report['hours'])
    c['measured_dc_hours'] = sum(r['measured_dc_kwh'] is not None for r in report['hours'])
    for i, a in enumerate(c['arrays']):
        entries = [r['arrays'][i] for r in report['hours']]
        a['measured_dc_hours'] = sum(e['measured_dc_kwh'] is not None for e in entries)
        a['coverage_hours'] = sum(e['measurement_coverage_seconds'] is not None for e in entries)
        a['statistics_estimated_hours'] = sum(e['measured_dc_source'] == 'recorder_hourly_mean_estimate' for e in entries)
    c['ghi_statistics_estimated_hours'] = sum(r['observed_ghi_source'] == 'recorder_hourly_mean_estimate' for r in report['hours'])

def dc_diagnostics(report, entities, records, units, metadata, status):
    result = []
    for i, array in enumerate(report['data_completeness']['arrays']):
        entity = entities[i] if i < len(entities) else None
        rows = records.get(entity, [])
        valid = sum(type(r.get('mean')) in (int, float) and isfinite(r['mean']) and r['mean'] >= 0 for r in rows)
        unit = units.get(entity)
        recovered = array.get('statistics_estimated_hours', 0)
        reason = ('mapping_missing_or_ineligible' if not entity else
                  'recorder_query_failed' if status == 'recorder_query_failed' else
                  'metadata_missing' if entity not in metadata else
                  'unsupported_power_unit' if unit not in ('W', 'kW', 'MW') else
                  'no_hourly_rows' if not rows else
                  'no_valid_means' if not valid else
                  'recovered' if recovered else 'no_matching_missing_intervals')
        result.append({'array_index': i+1, 'entity_id': entity, 'statistics_unit': unit,
                       'metadata_found': entity in metadata, 'has_mean': metadata.get(entity, {}).get('has_mean'),
                       'hourly_rows': len(rows), 'valid_nonnegative_means': valid,
                       'recovered_hours': recovered, 'status': reason})
    return result

async def enrich(hass, core, data):
    if data is None:
        return
    station = (core.registry.data.get('sources') or {}).get('local_weather_station') or {}
    entities = station.get('entities') or {} if station.get('enabled') else {}
    mapping = {k: entities[k] for k in FIELDS if isinstance(entities.get(k), str) and entities[k].startswith('sensor.')}
    configured = (core.registry.data.get('home_settings') or {}).get('pv_arrays') or []
    geometry, dc_entities = array_layout({}, configured)
    radiation = entities.get('solar_radiation')
    # Historical captures may use a different array mapping; do not guess it.
    def safe_entities(report):
        return dc_entities if report.get('forecast_basis') is None and report.get('pv_arrays') == geometry else []
    extra = {e for e in [radiation, *dc_entities] if isinstance(e, str) and e.startswith('sensor.')}
    now = datetime.now(timezone.utc)
    records, units, metadata, status = {}, {}, {}, 'not_configured'
    if (mapping or extra) and data.get('hours'):
        start = datetime.fromisoformat(data['hours'][0]['hour_end_utc']) - timedelta(hours=1)
        end = min(now, datetime.fromisoformat(data['hours'][-1]['hour_end_utc']))
        if end > start:
            try:
                from homeassistant.components.recorder import get_instance
                from homeassistant.components.recorder.statistics import statistics_during_period, get_metadata
                ids = set(mapping.values()) | extra
                def query():
                    meta = get_metadata(hass, statistic_ids=ids)
                    return statistics_during_period(hass, start, end, ids, 'hour', None, {'mean'}), {k: v[1].get('unit_of_measurement') for k,v in meta.items()}, {k: v[1] for k,v in meta.items()}
                records, units, metadata = await get_instance(hass).async_add_executor_job(query)
                status = 'available' if any(records.values()) else 'no_statistics'
            except Exception:
                status = 'recorder_query_failed'
    attach(data, records, units, mapping, now, status)

    for report in (data, data.get('v3_only_capture')):
        if isinstance(report, dict):
            attach_energy(report, records, units, radiation, safe_entities(report), now)
            report['historical_energy_statistics'] = {'status': status, 'coverage_seconds_verified': False, 'dc_mapping_eligible': bool(safe_entities(report)),
                'dc_diagnostics': dc_diagnostics(report, safe_entities(report), records, units, metadata, status)}
