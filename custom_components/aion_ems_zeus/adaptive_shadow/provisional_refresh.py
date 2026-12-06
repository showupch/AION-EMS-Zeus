"""Detached diagnostic refresh independent of authenticated forecast evaluation."""

from datetime import datetime, timezone
from errno import EDQUOT, ENOSPC
import logging
import sqlite3

from .configuration_error import ShadowConfigurationError
from .engine import Engine
from .native_config import NativeConfig
from .native_extract import KEY, refresh_entry
from .provisional_shadow import ProvisionalClockError, evaluate_from_recorder, fallback

_LOGGER = logging.getLogger(__name__)


def storage_reason(error):
    code = getattr(error, 'sqlite_errorcode', 0) & 0xFF
    if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return 'provisional_database_busy'
    if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
        return 'provisional_database_corrupt'
    if code == sqlite3.SQLITE_FULL or getattr(error, 'errno', None) in (ENOSPC, EDQUOT):
        return 'provisional_storage_full'
    if isinstance(error, OSError) or code in (sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_READONLY):
        return 'provisional_storage_unavailable'
    return 'provisional_database_error'


async def refresh_provisional(registry, core, entry, summary):
    runtime = registry.active(entry.entry_id)
    if runtime is None:
        return None
    runtime.provisional_diagnostic = None
    provider = NativeConfig(entry.entry_id)
    attempted = datetime.now(timezone.utc)

    def configuration_issue():
        if entry.options.get(KEY, {}).get('provisional_enabled') is not True:
            return 'collection_opt_in_required'
        try:
            if not refresh_entry(provider, core, entry):
                return 'adaptive_configuration_disabled'
            if Engine(provider()).key != Engine(runtime.view.provider()).key:
                return 'configuration_changed'
        except ShadowConfigurationError as exc:
            return exc.code
        except (ValueError, KeyError, TypeError):
            return 'invalid_adaptive_configuration'
        return None

    def publish(result, issue=None):
        previous = getattr(runtime, 'provisional_collection', {})
        identity_changed = issue in ('configuration_changed', 'invalid_adaptive_configuration')
        previous = {} if identity_changed else previous
        readiness = result.get('selection_readiness', {}) if result else {}
        result = result or {}
        status = result.get('collection_status')
        reason = (issue or result.get('collection_reason') or result.get('rejection')
                  or result.get('recorder_issue') or result.get('reason'))
        runtime.provisional_collection = {
            'status': status or 'waiting',
            'reason': reason,
            'recorder_issue': result.get('recorder_issue'),
            'last_attempted_refresh': attempted.isoformat(),
            'last_successful_refresh': (result.get('completed_at')
                                        or previous.get('last_successful_refresh')),
            'captured_forecast_count': result.get('captured_forecast_count', previous.get('captured_forecast_count')),
            'paired_training_days': readiness.get('paired_training_window_days', previous.get('paired_training_days')),
            'prospective_status': readiness.get('status'),
            'prospective_scored_days': readiness.get('consecutive_window_days_scored'),
            'prospective_required_days': readiness.get('required_prospective_days'),
            'prospective_pending_days': readiness.get('pending_trial_days'),
        }

    issue = configuration_issue()
    if issue:
        publish(None, issue)
        return None
    try:
        result = await evaluate_from_recorder(core.hass, entry.entry_id, provider(), summary, attempted)
    except ProvisionalClockError as exc:
        result = fallback(str(exc))
    except (OSError, sqlite3.Error) as exc:
        _LOGGER.debug('Provisional storage refresh failed', exc_info=True)
        result = fallback(storage_reason(exc))
    except Exception:
        _LOGGER.debug('Provisional refresh failed', exc_info=True)
        result = fallback('provisional_refresh_failed')
    if registry.active(entry.entry_id) is not runtime:
        return None
    issue = configuration_issue()
    if issue:
        publish(None, issue)
        return None
    publish(result)
    runtime.provisional_diagnostic = result
    return result
