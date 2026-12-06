"""Detached hourly price evidence; never dispatches or substitutes prices."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import isfinite


def utc(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError('timezone required')
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class Price:
    start: datetime
    end: datetime
    published: datetime
    expires: datetime
    import_rate: float
    export_rate: float
    currency: str
    source: str
    revision: str


def validate_window(rows, *, start, end, decision, currency, source, revision):
    start, end, decision = map(utc, (start, end, decision))
    hour = timedelta(hours=1)
    if end <= start or (end-start) % hour or start.minute or start.second or start.microsecond:
        raise ValueError('invalid hourly window')
    if not all(isinstance(v,str) and v.strip() for v in (currency,source,revision)):
        raise ValueError('missing provenance')
    cursor = start
    result = []
    for row in sorted(rows, key=lambda r: utc(r.start)):
        a,b,p,e = map(utc,(row.start,row.end,row.published,row.expires))
        if a != cursor or b-a != hour or b > end:
            raise ValueError('gap, overlap or invalid interval')
        if p > decision or e <= decision or e <= p:
            raise ValueError('price unavailable at decision')
        if (row.currency,row.source,row.revision) != (currency,source,revision):
            raise ValueError('price provenance mismatch')
        if not all(type(v) in (int,float) and isfinite(v) for v in (row.import_rate,row.export_rate)):
            raise ValueError('invalid price')
        result.append((a,b,row.import_rate,row.export_rate))
        cursor = b
    if cursor != end:
        raise ValueError('incomplete price coverage')
    return tuple(result)
