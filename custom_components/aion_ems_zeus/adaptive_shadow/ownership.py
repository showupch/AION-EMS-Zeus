"""Dormant per-entry lifecycle ownership; no publication or scheduling."""
from .ha_shadow_runtime import ShadowRuntime

class RuntimeRegistry:
    def __init__(self):
        self._entries = {}

    def contains(self, entry_id):
        return entry_id in self._entries

    def __bool__(self):
        return bool(self._entries)

    def register(self, entry_id):
        if entry_id in self._entries:
            raise RuntimeError('shadow entry already registered')
        self._entries[entry_id] = None

    def activate(self, entry_id, hass, root, provider, keys):
        if entry_id not in self._entries or self._entries[entry_id] is not None:
            raise RuntimeError('shadow entry not available')
        runtime = ShadowRuntime(hass, root, provider, keys, enabled=True)
        self._entries[entry_id] = runtime
        return runtime

    async def close(self, entry_id):
        runtime = self._entries.get(entry_id)
        if runtime is not None:
            await runtime.async_close()
        # Retain ownership if cancellation interrupts drain.
        self._entries.pop(entry_id, None)
