"""Dormant read-only Recorder adapter. Finalization requires independent evidence."""
from datetime import datetime, timezone, timedelta
from .engine import stamp, valid
from .recorder_ingest import ENERGY_UNITS_PER_KWH, hourly_intervals


def utc(value):
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError('naive timestamp')
        return value.astimezone(timezone.utc)
    if valid(value):
        return datetime.fromtimestamp(value, timezone.utc)
    return stamp(value).astimezone(timezone.utc)


def query_window(hass, source, start, end, observed, finalized_through, *, metadata, statistics):
    """Synchronous worker; source must be the independently configured energy sensor."""
    s,e,n,f = map(utc, (start,end,observed,finalized_through))
    if not isinstance(source,str) or not source.startswith('sensor.') or e-s != timedelta(days=1) or not e<=f<=n:
        raise ValueError('unverified source or window')
    meta = metadata(hass, statistic_ids={source}).get(source)
    if not meta:
        raise ValueError('missing metadata')
    m = meta[1]
    unit = m.get('unit_of_measurement')
    if m.get('statistic_id') != source or m.get('source') != 'recorder' or m.get('has_sum') is not True or unit not in ENERGY_UNITS_PER_KWH:
        raise ValueError('unverified energy metadata')
    # Request an explicit energy unit: Recorder may otherwise use the live
    # entity display unit rather than the stored metadata unit.
    raw = statistics(hass,s,e,{source},'hour',{'energy':'kWh'},{'change'})
    rows = raw.get(source)
    if not isinstance(rows,list):
        raise ValueError('missing statistics')
    normalized = [dict(start=utc(r['start']).isoformat(),end=utc(r['end']).isoformat(),change=r.get('change')) for r in rows]
    return hourly_intervals({source:normalized},source,s.isoformat(),e.isoformat(),n.isoformat(),unit='kWh',finalized_through=f.isoformat())


async def read_window(hass, source, start, end, finalized_through):
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.statistics import get_metadata, statistics_during_period
    def worker():
        return query_window(hass,source,start,end,datetime.now(timezone.utc),finalized_through,metadata=get_metadata,statistics=statistics_during_period)
    return await get_instance(hass).async_add_executor_job(worker)
