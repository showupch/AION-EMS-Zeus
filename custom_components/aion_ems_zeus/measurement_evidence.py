"""Availability rules for completed-day forecast comparisons."""

from math import isfinite

ENERGY_FIELDS = (
    "solar_energy_kwh", "house_energy_kwh", "grid_import_energy_kwh",
    "grid_export_energy_kwh", "battery_charge_energy_kwh", "battery_discharge_energy_kwh",
)

# These methods attach a convergent, per-metric source to a daily meter or
# a Recorder day. Integration estimates and initial counter seeds are excluded.
METER_METHODS = {"measured_daily_energy", "mapped_true_pv_daily_energy"}


def finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if isfinite(number) else None


def energy_value(value):
    number = finite_number(value)
    return number if number is not None and number >= 0 else None


def daily_meter_provenance(row, field):
    method = row.get(f"{field}_method")
    source = row.get(f"{field}_source")
    if method in METER_METHODS and isinstance(source, str) and source.strip():
        return {"method": method, "sources": [source]}
    return None


def project_completed_measurements(row, recorder_provenance):
    """Build a read-only evidence view; leave persisted totals as stored."""
    projected = {"date": row["date"]}
    provenance = {}
    for field in ENERGY_FIELDS:
        # For Recorder overlays the caller explicitly supplies an entry even
        # when the group has only partial coverage and cannot qualify.
        source = recorder_provenance.get(field, daily_meter_provenance(row, field))
        value = energy_value(row.get(field)) if source else None
        projected[field] = value
        if value is not None:
            provenance[field] = source
    projected["measurement_provenance"] = provenance
    return projected
