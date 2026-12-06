"""Explicit detached runtime factory. Call in an executor, never on HA loop."""
from .key_store import provision, entry_root
from .learning_store import LearningStore
from .ha_shadow_runtime import ShadowRuntime


def prepare(hass, root, entry_id, provider):
    key = provision(entry_root(root, entry_id))
    store = LearningStore(root, entry_id, provider, lambda *_: key)
    runtime = ShadowRuntime(hass, store.root, store.config, store.pipeline.keys, enabled=False)
    return store, runtime
