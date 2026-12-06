"""Async orchestration for an injected independent authority; no inferred finality."""
import asyncio

class FinalizationTick:
    def __init__(self, producer, scheduler, executor):
        self.producer = producer
        self.scheduler = scheduler
        self.executor = executor
        self._task = None
        self._closed = False

    async def tick(self, runtime, observed, *, metadata, statistics):
        if self._closed or not runtime.enabled:
            return 'disabled'
        if self._task is not None:
            return 'busy'
        async def run():
            try:
                status = await self.executor(self.producer.refresh, observed)
                if self._closed or not runtime.enabled:
                    return 'disabled'
                if status != 'published':
                    return 'deferred'
                return await self.scheduler.tick(runtime, self.producer.mapping_provider,
                    self.producer.mailbox, observed, metadata=metadata, statistics=statistics)
            except Exception:
                return 'unavailable'
            finally:
                self._task = None
        self._task = asyncio.create_task(run())
        return await asyncio.shield(self._task)

    async def close(self):
        self._closed = True
        if self._task is not None:
            await asyncio.shield(self._task)
        await self.executor(self.producer.mailbox.revoke)
