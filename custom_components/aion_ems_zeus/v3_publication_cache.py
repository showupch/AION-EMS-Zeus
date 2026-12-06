"""Entry-local, single-worker publication of immutable Lab snapshots."""
from asyncio import CancelledError, shield
from dataclasses import dataclass
from datetime import datetime, timezone
import logging

_LOGGER = logging.getLogger(__name__)


def _immutable(*_args, **_kwargs):
    raise TypeError("diagnostic snapshots are immutable")


class FrozenDict(dict):
    __slots__ = ()
    __setitem__ = __delitem__ = __ior__ = clear = pop = popitem = setdefault = update = _immutable

    def __deepcopy__(self, memo):
        return self


class FrozenList(list):
    __slots__ = ()
    __setitem__ = __delitem__ = __iadd__ = __imul__ = append = clear = extend = insert = pop = remove = reverse = sort = _immutable

    def __deepcopy__(self, memo):
        return self


def freeze(value):
    """Preserve normal JSON representation and share existing immutable rows."""
    if isinstance(value, (FrozenDict, FrozenList)):
        return value
    if isinstance(value, dict):
        return FrozenDict((key, freeze(item)) for key, item in value.items())
    if isinstance(value, list):
        return FrozenList(freeze(item) for item in value)
    if isinstance(value, tuple):
        return tuple(freeze(item) for item in value)
    return value


@dataclass(frozen=True, slots=True)
class Publication:
    state: str
    public: FrozenDict
    lab: FrozenDict
    production: FrozenDict
    captured_at: str


class ArchiveAuditCache:
    """Memoize the two whole-archive audits by their immutable dependencies."""

    def __init__(self):
        self._values = {}

    def get(self, name, archive_versions, settings, calculate):
        previous = self._values.get(name)
        if previous and previous[1] == settings and all(
            old is new for old, new in zip(previous[0], archive_versions, strict=True)
        ):
            return previous[2]
        value = freeze(calculate())
        if value.get("status") != "diagnostic_error":
            self._values[name] = (archive_versions, settings, value)
        return value


class DiagnosticPublisher:
    """Keep at most one running and one pending diagnostic generation."""

    def __init__(self, hass, build, notify):
        self._hass = hass
        self._build = build
        self._notify = notify
        self._audits = ArchiveAuditCache()
        self._pending = None
        self._worker = None
        self._job = None
        self._closed = False
        self.snapshot = None
        self.requested_at = None
        self.published_at = None
        self.status = "waiting"

    def request(self, inputs):
        if self._closed:
            return
        self._pending = inputs
        self.requested_at = inputs.observed.isoformat()
        if self.status != "refreshing":
            self.status = "refreshing"
            self._notify()
        if self._worker is None:
            self._worker = self._hass.async_create_background_task(
                self._drain(), "Zeus Forecast Lab diagnostics", eager_start=False
            )

    async def _drain(self):
        try:
            while self._pending is not None and not self._closed:
                inputs, self._pending = self._pending, None
                try:
                    self._job = self._hass.async_add_executor_job(self._build, inputs, self._audits)
                    result = await shield(self._job)
                except CancelledError:
                    # Keep ownership until the detached work has really ended.
                    self._pending = None
                    try:
                        await shield(self._job)
                    except Exception:
                        _LOGGER.debug("Cancelled diagnostic job failed", exc_info=True)
                    if not self._closed:
                        self.status = "failed"
                        self._notify()
                    raise
                except Exception:
                    _LOGGER.warning("Forecast Lab diagnostic refresh failed", exc_info=True)
                    if self._pending is None and not self._closed:
                        self.status = "failed"
                        self._notify()
                else:
                    if self._pending is None and not self._closed:
                        self.snapshot = result
                        self.published_at = datetime.now(timezone.utc).isoformat()
                        self.status = "current"
                        self._notify()
                finally:
                    if self._job is not None and self._job.done():
                        # Retrieve any exception if cancellation raced with completion.
                        if not self._job.cancelled():
                            self._job.exception()
                        self._job = None
        finally:
            self._worker = None

    def freshness(self):
        return {
            "diagnostic_snapshot_status": self.status,
            "diagnostic_requested_at": self.requested_at,
            "diagnostic_published_at": self.published_at,
            "diagnostic_observed_at": self.snapshot.captured_at if self.snapshot else None,
        }

    async def close(self):
        self._closed = True
        self._pending = None
        if worker := self._worker:
            try:
                await shield(worker)
            except CancelledError:
                if not worker.cancelled():
                    raise
            finally:
                if worker.done():
                    self._worker = None
        if self._job is not None:
            # An executor job cannot be stopped by cancelling its awaiter.
            try:
                await shield(self._job)
            except Exception:
                _LOGGER.debug("Diagnostic worker failed while draining", exc_info=True)
            self._job = None
