"""Read-only provisional Recorder observations; never grants finality."""
from .ha_recorder import query_window, utc
from .unified import digest


def observe(hass, source, start, end, observed, *, metadata, statistics):
    # Reuse strict bucket validation, but never expose its finality flag.
    rows = query_window(hass, source, start, end, observed, end,
                        metadata=metadata, statistics=statistics)
    for row in rows:
        row['final'] = False
    return rows


def revision(rows):
    """Content identity independent of observation time; no signing authority."""
    if len(rows) != 24 or any(r.get('final') is not False for r in rows):
        raise ValueError('expected provisional observations')
    return digest([[r['source'], r['start'], r['end'], r['energy_kwh']] for r in rows])


def compare(previous, current):
    if [(r['source'], r['start'], r['end']) for r in previous] != [(r['source'], r['start'], r['end']) for r in current]:
        raise ValueError('different observation windows')
    return 'unchanged' if revision(previous) == revision(current) else 'corrected'
