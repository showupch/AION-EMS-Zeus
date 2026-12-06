"""Detached presentation selector. This module supplies no control authority."""

from copy import deepcopy
from dataclasses import dataclass
from datetime import timedelta

from .engine import valid
from .ha_recorder import utc
from .native_sensor import FORECAST_FIELDS, native_snapshot
from .unified import digest

MIN_DAYS = 7
MIN_COVERAGE = .9
MIN_CONFIDENCE = 70
MAX_AGE = timedelta(minutes=30)
MAX_VALIDATION_AGE = timedelta(days=2)

TOTALS = (
    'expected_solar_next_24h_kwh', 'expected_solar_following_24h_kwh',
    'expected_consumption_next_24h_kwh', 'expected_consumption_following_24h_kwh',
    'expected_grid_import_next_24h_kwh', 'expected_grid_export_next_24h_kwh',
)
CURVE_POWER = ('solar_power_w', 'house_power_w', 'flexible_surplus_power_w',
               'grid_import_power_w', 'grid_export_power_w')


@dataclass(frozen=True)
class ForecastScope:
    entry_id: str
    fingerprint: str
    model_revision: str


@dataclass(frozen=True)
class PromotionAuthorization:
    """Release approval from trusted code, scoped to one model and installation."""

    scope: ForecastScope
    approval_id: str
    issued_at: str
    expires_at: str


@dataclass(frozen=True)
class ProspectiveValidation:
    """Result supplied by a trusted paired, prospective evaluation boundary."""

    scope: ForecastScope
    provenance: str
    evaluated_at: str
    consecutive_days: int
    coverage: float
    confidence: float
    v2_mae_kwh: float
    candidate_mae_kwh: float
    deteriorating: bool


@dataclass(frozen=True)
class PresentationCandidate:
    scope: ForecastScope
    baseline_digest: str
    issued_at: str
    expires_at: str
    summary: dict
    validation: ProspectiveValidation


@dataclass(frozen=True)
class OfficialForecast:
    """Exactly one forecast state and its dashboard attributes, plus internal diagnostics."""

    state: object
    attributes: dict
    diagnostics: dict


def baseline_digest(summary):
    state, attributes = native_snapshot(summary)
    return digest([state, attributes])


def _same_axis(new_rows, old_rows, axis, valid_row):
    if not isinstance(new_rows, list) or not isinstance(old_rows, list) or not new_rows:
        return False
    new_axis = [axis(row) for row in new_rows]
    old_axis = [axis(row) for row in old_rows]
    return (len(set(new_axis)) == len(new_axis) and new_axis == sorted(new_axis)
            and new_axis == old_axis and all(valid_row(row) for row in new_rows))


def _complete_presentation(summary, baseline):
    """Require a whole presentation, rather than overlaying an adaptive solar scalar."""
    return (
        isinstance(summary, dict)
        and summary.get('status') == 'Ready'
        and summary.get('forecast_engine_mode') == 'adaptive'
        and all(field in summary and (baseline.get(field) is None or summary[field] is not None)
                for field in FORECAST_FIELDS)
        and utc(summary['rolling_horizon_started_at']) == utc(baseline['rolling_horizon_started_at'])
        and summary['rolling_horizon'] is True
        and summary['forecast_horizon_hours'] == baseline['forecast_horizon_hours']
        and all(valid(summary[field]) for field in TOTALS)
        and isinstance(summary['energy_plan'], dict) and bool(summary['energy_plan'])
        and isinstance(summary['surplus_windows'], list)
        and isinstance(summary['recommendations'], list)
        and summary['safety'] == baseline['safety']
        and summary['recorder_safe'] is True
        and _same_axis(summary['forecast_curve_24h'], baseline['forecast_curve_24h'],
                       lambda row: utc(row['time']),
                       lambda row: all(valid(row.get(field)) for field in CURVE_POWER))
        and _same_axis(summary['daily_forecast'], baseline['daily_forecast'],
                       lambda row: row['date'],
                       lambda row: valid(row.get('expected_solar_kwh')))
    )


def select(baseline, *, observed=None, scope=None, candidate=None, authorization=None,
           learning_status=None):
    """Stateless selection, safe on restart and independent of the engine's V2 output.

    An adaptive producer must supply a complete reprojected presentation and
    current authenticated lifecycle and validation evidence. The native call
    in this checkpoint deliberately supplies neither approval nor a producer.
    """
    def fallback(reason):
        state, attributes = native_snapshot(baseline)
        mode = 'legacy' if attributes['forecast_engine_mode'] == 'legacy' else 'v2'
        return OfficialForecast(state, attributes, dict(selected=mode, reason=reason))

    if authorization is None:
        return fallback('promotion_not_authorized')
    if candidate is None:
        return fallback('candidate_unavailable')
    if not isinstance(candidate, PresentationCandidate):
        return fallback('unsupported_candidate')
    if not isinstance(authorization, PromotionAuthorization) or not isinstance(scope, ForecastScope):
        return fallback('invalid_promotion_scope')
    if (not all(isinstance(value, str) and value.strip()
                for value in (scope.entry_id, scope.fingerprint, scope.model_revision, authorization.approval_id))
            or candidate.scope != scope or authorization.scope != scope):
        return fallback('promotion_scope_mismatch')
    report = candidate.validation
    if not isinstance(report, ProspectiveValidation) or report.scope != scope:
        return fallback('validation_scope_mismatch')
    if report.provenance != 'authenticated_finalized':
        return fallback('provisional_evidence_only')
    if learning_status != 'restored':
        return fallback('authenticated_learning_unavailable')

    try:
        now = utc(observed)
        approved_until = utc(authorization.expires_at)
        if not utc(authorization.issued_at) <= now < approved_until:
            return fallback('promotion_authorization_expired')
        if (baseline.get('status') != 'Ready' or baseline.get('forecast_engine_mode') != 'v2'
                or not timedelta(0) <= now - utc(baseline['rolling_horizon_started_at']) < MAX_AGE):
            return fallback('v2_reference_unavailable')
        if candidate.baseline_digest != baseline_digest(baseline):
            return fallback('v2_reference_changed')
        issued, expires = utc(candidate.issued_at), utc(candidate.expires_at)
        if (not issued <= now < expires or expires - issued > MAX_AGE
                or issued < utc(baseline['rolling_horizon_started_at'])):
            return fallback('candidate_expired_or_unverified')
        evaluated = utc(report.evaluated_at)
        if not timedelta(0) <= now - evaluated < MAX_VALIDATION_AGE:
            return fallback('validation_stale')
        if report.deteriorating is not False:
            return fallback('accuracy_deteriorating')
        if (type(report.consecutive_days) is not int or report.consecutive_days < MIN_DAYS
                or not valid(report.coverage) or not MIN_COVERAGE <= report.coverage <= 1):
            return fallback('insufficient_coverage')
        if not valid(report.confidence) or not MIN_CONFIDENCE <= report.confidence <= 100:
            return fallback('insufficient_confidence')
        if (not valid(report.v2_mae_kwh) or report.v2_mae_kwh == 0 or not valid(report.candidate_mae_kwh)
                or report.candidate_mae_kwh > .9 * report.v2_mae_kwh):
            return fallback('insufficient_accuracy')
        presentation = deepcopy(candidate.summary)
        if not _complete_presentation(presentation, baseline):
            return fallback('incomplete_presentation')
        state, attributes = native_snapshot(presentation)
        valid_until = min(approved_until, expires, evaluated + MAX_VALIDATION_AGE,
                          utc(baseline['rolling_horizon_started_at']) + MAX_AGE)
        return OfficialForecast(state, attributes, dict(selected='adaptive', reason='promotion_eligible',
                                                        model_revision=scope.model_revision,
                                                        valid_until=valid_until.isoformat()))
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return fallback('invalid_selection_input')


def internal_diagnostics(selection, provisional=None):
    """Expose readiness for review without treating it as an approval."""
    result = deepcopy(selection.diagnostics)
    readiness = provisional.get('selection_readiness') if isinstance(provisional, dict) else None
    if isinstance(readiness, dict):
        result['provisional_readiness'] = deepcopy(readiness)
    return result
