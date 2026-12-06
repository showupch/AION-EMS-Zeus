"""Explicit, detached secure activation; no scheduling or publication."""
import asyncio
from .secure_learning import prepare

class SecureLifecycle:
    def __init__(self):
        self._entries = {}
        self._bridges = {}
        self._closing = {}

    def contains(self, entry_id):
        return entry_id in self._entries

    def active(self, entry_id):
        item = self._entries.get(entry_id)
        return item if getattr(item, "enabled", False) is True else None

    def __bool__(self):
        return bool(self._entries)

    def register(self, entry_id):
        if self.contains(entry_id):
            raise RuntimeError("entry already owned")
        self._entries[entry_id] = None

    async def activate(self, hass, root, entry_id, provider, *, enabled=False):
        if enabled is not True:
            return None
        if entry_id in self._closing or self._entries.get(entry_id) is not None:
            raise RuntimeError('entry already owned')
        reserved = entry_id in self._entries
        async def initialize():
            def work():
                store, runtime = prepare(hass, root, entry_id, provider)
                store.resume_committed_recovery()
                if store.inspect()['status'] not in ('warmup', 'restored'):
                    raise ValueError('learning state unavailable')
                return runtime
            return await hass.async_add_executor_job(work)
        task = asyncio.create_task(initialize())
        self._entries[entry_id] = task
        try:
            runtime = await asyncio.shield(task)
        except asyncio.CancelledError:
            # Ownership remains until explicit close drains initialization.
            raise
        except Exception:
            if self._entries.get(entry_id) is task:
                if reserved:
                    self._entries[entry_id] = None
                else:
                    self._entries.pop(entry_id)
            return None
        if self._entries.get(entry_id) is not task:
            return None
        runtime.enabled = True
        self._entries[entry_id] = runtime
        return runtime

    def attach_recorder(self, entry_id, producer, *, attach=None, correction_reader=None):
        """Attach only a trusted producer to an owned, active runtime."""
        from .finalization_producer import FinalizationProducer
        if not isinstance(producer, FinalizationProducer) or not callable(producer.trusted_reader):
            raise ValueError('independent finalization producer required')
        if correction_reader is not None and not callable(correction_reader):
            raise ValueError("independent correction reader required")
        runtime = self.active(entry_id)
        if runtime is None or entry_id in self._closing or entry_id in self._bridges:
            raise RuntimeError('runtime unavailable or already scheduled')
        if attach is None:
            from .ha_recorder_orchestration import attach
        bridge = (attach(runtime.hass, runtime, producer) if correction_reader is None
                  else attach(runtime.hass, runtime, producer, correction_reader=correction_reader))
        self._bridges[entry_id] = bridge
        return bridge

    def attach_native_settlement(self, entry_id, source):
        from .ha_native_settlement import attach

        runtime = self.active(entry_id)
        if runtime is None or entry_id in self._closing or entry_id in self._bridges:
            raise RuntimeError('runtime unavailable or already scheduled')
        bridge = attach(runtime.hass, runtime, source)
        self._bridges[entry_id] = bridge
        return bridge

    async def close(self, entry_id):
        task = self._closing.get(entry_id)
        if task is None:
            task = asyncio.create_task(self._close_owned(entry_id))
            self._closing[entry_id] = task
            def finished(done):
                if self._closing.get(entry_id) is done:
                    self._closing.pop(entry_id)
                if not done.cancelled():
                    done.exception()
            task.add_done_callback(finished)
        await asyncio.shield(task)

    async def _close_owned(self, entry_id):
        bridge = self._bridges.get(entry_id)
        if bridge is not None:
            await bridge.close()
            self._bridges.pop(entry_id)

        item = self._entries.get(entry_id)
        if item is None:
            self._entries.pop(entry_id, None)
            return
        if isinstance(item, asyncio.Task):
            # Mark closing before awaiting so activation cannot publish runtime.
            self._entries[entry_id] = closing = (item,)
        elif isinstance(item, tuple):
            closing = item
        else:
            await item.async_close()
            if self._entries.get(entry_id) is item:
                self._entries.pop(entry_id)
            return
        try:
            runtime = await asyncio.shield(closing[0])
        except Exception:
            runtime = None
        if runtime is not None:
            await runtime.async_close()
        if self._entries.get(entry_id) is closing:
            self._entries.pop(entry_id)
