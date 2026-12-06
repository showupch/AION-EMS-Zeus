"""Trusted HA integration contract for source-settled daily PV measurements."""

from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta

from .engine import Engine, valid
from .ha_recorder import utc
from .hardened import sign
from .historical_reconciliation import reconcile_daily_transaction
from .unified import digest

SOURCES = 'aion_ems_zeus_native_settlements'
MAX_SETTLEMENTS = 64


@dataclass(frozen=True)
class DailySettlement:
    """The source certifies complete net generation for the exact interval.

    Revisions are source-assigned and persistent. A correction explicitly
    names the previous revision by following it in the source sequence.
    """

    source: str
    fingerprint: str
    day: str
    start: str
    end: str
    issued: str
    revision: int
    energy_kwh: float


@dataclass(frozen=True)
class NativeSettlementSource:
    """Read-only source-of-record callback registered by the entity owner.

    fetch takes (fingerprint, observed) and returns a bounded tuple of settled
    day reports, including pending revisions in order. A source must only
    register when its upstream contract proves coverage and revision history.
    """

    entity_id: str
    owner_entry_id: str
    stream_id: str
    fetch: object

    def __post_init__(self):
        if (not isinstance(self.entity_id, str) or not self.entity_id.startswith('sensor.')
                or not isinstance(self.owner_entry_id, str) or not self.owner_entry_id
                or not isinstance(self.stream_id, str) or not self.stream_id
                or not callable(self.fetch)):
            raise ValueError('invalid native settlement source')


def validate(report, config, observed):
    if (not isinstance(report, DailySettlement) or report.fingerprint != config.key
            or report.source != config.config['actual_source'] or not valid(report.energy_kwh)
            or type(report.revision) is not int or report.revision < 1):
        raise ValueError('invalid settlement identity')
    day = date.fromisoformat(report.day)
    start = datetime.combine(day, time(), config.zone)
    end = datetime.combine(day + timedelta(days=1), time(), config.zone)
    if (report.day != day.isoformat() or utc(report.start) != start or utc(report.end) != end
            or not utc(report.end) <= utc(report.issued) <= utc(observed)):
        raise ValueError('invalid settlement coverage or chronology')
    fields = asdict(report)
    for name in ('start', 'end', 'issued'):
        fields[name] = utc(fields[name]).isoformat()
    fields['energy_kwh'] = float(report.energy_kwh)
    return digest(fields)


def ingest_settlements(pipeline, reports, source, observed, check_source):
    """Pin owner and configuration and commit each batch under the durable guard."""
    if not isinstance(reports, tuple) or len(reports) > MAX_SETTLEMENTS:
        raise ValueError('invalid settlement batch')
    if not reports:
        return 'deferred'
    config = Engine(pipeline.provider())
    if not isinstance(source, NativeSettlementSource) or source.entity_id != config.config['actual_source']:
        raise ValueError('native settlement source does not match configuration')
    validated = [(report, validate(report, config, observed)) for report in reports]
    with pipeline.guard() as (p, c):
        if c.key != config.key:
            raise ValueError('settlement configuration changed')
        with closing(p.connect(c)) as db, db:
            p.setup(db)
            db.execute('CREATE TABLE IF NOT EXISTS native_settlements '
                       '(fingerprint TEXT, day TEXT, revision INTEGER, data TEXT NOT NULL, '
                       'PRIMARY KEY(fingerprint, day, revision))')
            if db.execute('SELECT 1 FROM state WHERE id=1 AND fingerprint=?', (c.key,)).fetchone() is None:
                return 'deferred'
            # Recover the accepted daily evidence independently of the source cursor.
            p.replay_verified(db, c)
            retained = p.load(db, c).engine.rows
            db.execute('CREATE TABLE IF NOT EXISTS native_settlement_owner '
                       '(fingerprint TEXT PRIMARY KEY, data TEXT NOT NULL)')
            owner = dict(entry=source.owner_entry_id, stream=source.stream_id)
            existing_owner = db.execute('SELECT data FROM native_settlement_owner WHERE fingerprint=?',
                                        (c.key,)).fetchone()
            if existing_owner is not None and p.open(c, existing_owner[0]) != owner:
                raise ValueError('settlement stream changed for active configuration')
            statuses = set()
            advanced = set()
            for report, identity in sorted(validated, key=lambda item: (item[0].day, item[0].revision)):
                known = db.execute('SELECT data FROM native_settlements WHERE fingerprint=? AND day=? AND revision=?',
                                   (c.key, report.day, report.revision)).fetchone()
                if known:
                    record = p.open(c, known[0])
                    if (record['day'], record['owner'], record['revision'], record['identity']) != (
                            report.day, owner, report.revision, identity):
                        raise ValueError('conflicting settlement revision')
                    continue
                if report.day in advanced:
                    continue
                previous = db.execute('SELECT data FROM native_settlements WHERE fingerprint=? AND day=? '
                                      'ORDER BY revision DESC LIMIT 1', (c.key, report.day)).fetchone()
                prior = p.open(c, previous[0]) if previous else None
                if prior is not None:
                    if prior['day'] != report.day or prior['owner'] != owner:
                        raise ValueError('settlement owner changed')
                    if (report.revision != prior['revision'] + 1
                            or utc(report.issued) <= utc(prior['issued'])):
                        raise ValueError('settlement revision conflict')
                else:
                    row = retained.get(report.day)
                    if row is None or row['baseline'] is None:
                        continue
                    if row['eligible'] or report.revision != 1:
                        raise ValueError('settlement ancestry unavailable')
                event = dict(kind='actual', day=report.day, at=utc(observed).isoformat(),
                             measured=utc(report.issued).isoformat(), actual=report.energy_kwh,
                             source=report.source, final=True)
                if prior is None:
                    status = p.ingest_daily_transaction(db, c, event)
                else:
                    correction = (event, sign(c.config, event, p.key(c)))
                    status = reconcile_daily_transaction(p, c, db, (correction,), event['at'])
                db.execute('INSERT OR IGNORE INTO native_settlement_owner VALUES (?,?)',
                           (c.key, p.seal(c, owner)))
                statuses.add(status)
                advanced.add(report.day)
                record = dict(day=report.day, owner=owner, revision=report.revision,
                              identity=identity, issued=event['measured'])
                db.execute('INSERT INTO native_settlements VALUES (?,?,?,?)',
                           (c.key, report.day, report.revision, p.seal(c, record)))
            check_source()
            p.pin(c)
    if 'reconciled' in statuses:
        return 'reconciled'
    return 'accepted' if 'accepted' in statuses else 'unchanged'
