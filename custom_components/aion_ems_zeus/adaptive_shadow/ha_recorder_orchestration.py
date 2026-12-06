"""Opt-in HA timer bridge; independent finality remains mandatory."""
import asyncio
from datetime import timedelta
from .finalization_tick import FinalizationTick
from .finalization_scheduler import WindowScheduler

class RecorderOrchestration:
    def __init__(self, hass, runtime, producer, *, subscribe, metadata, statistics,
                 interval=timedelta(minutes=15), correction_reader=None):
        if not isinstance(interval, timedelta) or interval <= timedelta(0):
            raise ValueError('invalid interval')
        if runtime.enabled is not True:
            raise ValueError('runtime disabled')
        self.runtime = runtime
        self.correction_reader = correction_reader
        self.tick = FinalizationTick(producer, WindowScheduler(), hass.async_add_executor_job)
        self.metadata, self.statistics = metadata, statistics
        self.closed = False
        self.worker = None
        self.unsubscribe = subscribe(hass, self.on_interval, interval)

    async def on_interval(self, now):
        if self.closed or not self.runtime.enabled:
            return 'disabled'
        if self.worker is not None:
            return 'busy'
        async def run():
            try:
                if self.correction_reader is not None:
                    status = await self.runtime.reconcile_history(self.correction_reader, now.isoformat())
                    if status not in ('reconciled', 'unchanged', 'deferred'):
                        return status
                return await self.tick.tick(self.runtime, now, metadata=self.metadata,
                                            statistics=self.statistics)
            finally:
                self.worker = None
        self.worker = asyncio.create_task(run())
        return await asyncio.shield(self.worker)

    async def close(self):
        if not self.closed:
            self.closed = True
            try:
                self.unsubscribe()
            finally:
                await self.tick.close()
                if self.worker is not None:
                    await asyncio.shield(self.worker)


def attach(hass, runtime, producer, *, correction_reader=None):
    from homeassistant.helpers.event import async_track_time_interval
    from homeassistant.components.recorder.statistics import get_metadata, statistics_during_period
    return RecorderOrchestration(hass, runtime, producer, subscribe=async_track_time_interval,
                                 metadata=get_metadata, statistics=statistics_during_period,
                                 correction_reader=correction_reader)
