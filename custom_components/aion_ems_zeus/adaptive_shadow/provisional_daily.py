"""Read complete-looking calendar-day observations. These are always provisional."""

from datetime import datetime, time, timedelta
from math import fsum

from .engine import valid
from .ha_recorder import utc
from .recorder_ingest import ENERGY_UNITS_PER_KWH

HOUR = timedelta(hours=1)


class RecorderWindowError(ValueError):
    """A bounded public reason for unavailable provisional statistics."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason.replace('_', ' '))


def read_days(hass, config, days, *, metadata, statistics):
    source = config.config['actual_source']
    data = metadata(hass, statistic_ids={source}).get(source)
    if data is None:
        raise RecorderWindowError('missing_recorder_metadata')
    meta = data[1]
    if (meta.get('statistic_id') != source or meta.get('source') != 'recorder'
            or meta.get('has_sum') is not True or meta.get('unit_of_measurement') not in ENERGY_UNITS_PER_KWH):
        raise RecorderWindowError('unsupported_recorder_source')

    boundaries = [utc(datetime.combine(day, time(), config.zone))
                  for day in (*days, days[-1] + timedelta(days=1))]
    if any(t.minute or t.second or t.microsecond for t in boundaries):
        raise RecorderWindowError('unsupported_recorder_midnight_boundary')
    rows = statistics(hass, boundaries[0], boundaries[-1], {source}, 'hour',
                      {'energy': 'kWh'}, {'change'}).get(source)
    if not isinstance(rows, list) or len(rows) > 25 * len(days):
        raise RecorderWindowError('missing_or_oversized_recorder_window')

    values = {}
    invalid = set()
    for row in rows:
        start, end = utc(row['start']), utc(row['end'])
        if (not boundaries[0] <= start < end <= boundaries[-1] or end - start != HOUR
                or start.minute or start.second or start.microsecond):
            raise RecorderWindowError('invalid_recorder_bucket_boundaries')
        value = row.get('change')
        if start in values or not valid(value) or value > 1.5 * config.cap:
            invalid.add(start)
        values[start] = value

    observed = {}
    for day, start, end in zip(days, boundaries[:-1], boundaries[1:], strict=True):
        hours = (end - start) // HOUR
        if hours not in (23, 24, 25):
            continue
        buckets = [start + i * HOUR for i in range(hours)]
        if all(bucket in values and bucket not in invalid for bucket in buckets):
            total = fsum(values[bucket] for bucket in buckets)
            if total <= min(16, 1.5 * hours) * config.cap:
                observed[day.isoformat()] = total
    return observed
