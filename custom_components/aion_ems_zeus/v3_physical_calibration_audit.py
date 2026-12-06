"""Inventory DC evidence without fitting incompatible AC/loss-adjusted forecasts."""
from datetime import datetime, timezone
from math import isfinite
from collections import Counter


def number(v):
    return type(v) in (int, float) and isfinite(v) and v >= 0


def audit(hours, arrays, now):
    arrays = [a for a in (arrays or []) if isinstance(a, dict)]
    ids = [a.get('power_entity') for a in arrays]
    counts = Counter(ids)
    records = {}
    duplicates = set()
    for row in hours:
        try:
            t = datetime.fromisoformat(row['hour_end_utc'])
            if t.utcoffset() is None or t > now or t.minute or t.second or t.microsecond:
                continue
            t = t.astimezone(timezone.utc)
            if t in records: duplicates.add(t)
            records[t] = row
        except (KeyError, TypeError, ValueError):
            continue
    results = []
    for a, entity in zip(arrays, ids):
        mapped = isinstance(entity, str) and entity.startswith('sensor.') and counts[entity] == 1
        complete = positive = 0
        for t, row in records.items():
            if not mapped or t in duplicates: continue
            entries = [e for e in row.get('arrays', []) if isinstance(e, dict) and e.get('entity_id') == entity]
            if len(entries) != 1: continue
            e = entries[0]; coverage = e.get('coverage_seconds'); value = e.get('measured_kwh')
            if number(coverage) and 3300 <= coverage <= 3600 and number(value):
                complete += 1; positive += value > 0
        results.append(dict(name=a.get('name'), entity_id=entity, mapping_unique=mapped,
                            complete_measurement_hours=complete, positive_energy_hours=positive,
                            eligible_calibration_hours=0, operational_factor=1.0, candidate_factor=None))
    return dict(status='awaiting_comparable_dc_evidence', mode='read_only_shadow', learning_enabled=False,
                production_applied=False, control_permission=False, accuracy_validated=False,
                dc_archive_records=len(hours), unique_completed_hours=len(records)-len(duplicates),
                duplicate_hours=len(duplicates), arrays=results,
                forecast_energy_basis='loss_adjusted_not_raw_dc',
                matched_temperature_wind_verified=False,
                note='Measurement inventory only. Existing hourly forecasts are loss-adjusted; raw DC predictions with matched geometry and weather are required before fitting.')
