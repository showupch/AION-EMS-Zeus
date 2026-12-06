"""Detached opt-in runtime. Drain executor work before releasing ownership."""
import asyncio
from copy import deepcopy
from .shadow_view import ShadowView

class ShadowRuntime:
    def __init__(self, hass, root, provider, keys, *, enabled=False):
        self.hass = hass
        self.enabled = enabled is True
        self.view = ShadowView(root, provider, keys)
        self.lock = asyncio.Lock()
        self._worker = None
        self._closed = False
        self._provisional_diagnostic = None
        self.provisional_collection = {}
        self._provisional_worker = None

    @property
    def provisional_diagnostic(self):
        from datetime import datetime, timezone
        from .prospective_shadow import diagnostic_at

        if self._closed or not self.enabled:
            return None
        return diagnostic_at(self._provisional_diagnostic, datetime.now(timezone.utc))

    @provisional_diagnostic.setter
    def provisional_diagnostic(self, result):
        self._provisional_diagnostic = result

    async def _execute(self, fn, *args):
        async with self.lock:
            return await self.hass.async_add_executor_job(fn, *args)

    def _finished(self, task):
        if not task.cancelled():
            task.exception()  # consume errors even if requesting task disappeared
        if self._worker is task:
            self._worker = None

    async def refresh_provisional(self, refresh, *args):
        """Own and drain the Recorder job even if the publishing entity is removed."""
        if self._closed or not self.enabled or self._provisional_worker is not None:
            return
        worker = asyncio.create_task(refresh(*args))
        self._provisional_worker = worker

        def finish(task):
            self._provisional_worker = None
            if not task.cancelled():
                task.exception()

        worker.add_done_callback(finish)
        await asyncio.shield(worker)

    async def async_close(self):
        self._closed = True
        self.enabled = False
        for worker in (self._worker, self._provisional_worker):
            if worker is not None:
                try:
                    await asyncio.shield(worker)
                except Exception:
                    pass

    async def evaluate(self, summary, now, battery, solar_limit_w):
        original = deepcopy(summary)
        def fallback(status):
            return dict(shadow_only=True, production=original, candidate=None, status=status)
        if self._closed:
            return fallback('closed')
        if not self.enabled:
            return fallback('disabled')
        if self._worker is not None or self.lock.locked():
            return fallback('busy')
        worker = asyncio.create_task(self._execute(self.view.evaluate, original, now, deepcopy(battery), solar_limit_w))
        self._worker = worker
        worker.add_done_callback(self._finished)
        try:
            result = await asyncio.shield(worker)
            return fallback('closed') if self._closed else result
        except Exception:
            return fallback('unavailable')

    async def accepted_windows(self, observed):
        if self._closed or not self.enabled or self._worker is not None or self.lock.locked():
            return None
        worker = asyncio.create_task(self._execute(self.view.pipeline.accepted_windows, observed))
        self._worker = worker
        worker.add_done_callback(self._finished)
        try:
            result = await asyncio.shield(worker)
            return None if self._closed else result
        except Exception:
            return None

    async def ingest_measurements(self, mapping_provider, finalization_provider,
                                  start, end, observed, *, metadata, statistics):
        """Run one finalized window through the same drained worker as evaluation."""
        from .native_measurement import ingest
        if self._closed:
            return 'closed'
        if not self.enabled:
            return 'disabled'
        if self._worker is not None or self.lock.locked():
            return 'busy'
        def work():
            return ingest(self.view, self.hass, mapping_provider,
                          finalization_provider, start, end, observed,
                          metadata=metadata, statistics=statistics)
        worker = asyncio.create_task(self._execute(work))
        self._worker = worker
        worker.add_done_callback(self._finished)
        try:
            result = await asyncio.shield(worker)
            return 'closed' if self._closed else result
        except Exception:
            return 'unavailable'

    async def ingest_native_settlements(self, source, fingerprint, observed, check_source):
        from .engine import Engine
        from .native_settlement import ingest_settlements

        def work():
            if Engine(self.view.provider()).key != fingerprint:
                return 'deferred'
            reports = source.fetch(fingerprint, observed)
            check_source()
            return ingest_settlements(self.view.pipeline, reports, source, observed, check_source)
        return await self._run_ingress(work)

    async def reconcile_history(self, correction_reader, observed):
        """Read independent signed corrections and reconcile in the owned worker."""
        from .historical_reconciliation import reconcile_daily

        def work():
            corrections = correction_reader(observed)
            if not corrections:
                return 'deferred'
            return reconcile_daily(self.view.pipeline, corrections, observed)
        return await self._run_ingress(work)

    async def _run_ingress(self, work):
        if self._closed or not self.enabled:
            return 'disabled'
        if self._worker is not None or self.lock.locked():
            return 'busy'
        worker = asyncio.create_task(self._execute(work))
        self._worker = worker
        worker.add_done_callback(self._finished)
        try:
            result = await asyncio.shield(worker)
            return 'closed' if self._closed else result
        except Exception:
            return 'unavailable'
