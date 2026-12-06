"""Own a source-settlement timer using Home Assistant's entity ownership contract."""

import asyncio
from datetime import timedelta

from .engine import Engine
from .native_settlement import SOURCES, NativeSettlementSource


def resolve(hass, entity_id):
    """Event-loop only. Generic state attributes and Recorder never enroll a source."""
    source = hass.data.get(SOURCES, {}).get(entity_id)
    if source is None:
        return None
    from homeassistant.config_entries import ConfigEntryState
    from homeassistant.helpers import entity_registry

    if not isinstance(source, NativeSettlementSource) or source.entity_id != entity_id:
        raise ValueError('invalid native settlement registration')
    entity = entity_registry.async_get(hass).async_get(entity_id)
    owner = hass.config_entries.async_get_entry(source.owner_entry_id)
    if (entity is None or entity.disabled_by is not None or entity.config_entry_id != source.owner_entry_id
            or owner is None or owner.domain != entity.platform or owner.state is not ConfigEntryState.LOADED):
        raise ValueError('native settlement owner is not loaded or does not own the entity')
    return source


class NativeSettlementBridge:
    def __init__(self, hass, runtime, source, subscribe):
        self.hass, self.runtime, self.source = hass, runtime, source
        self.closed = False
        self.worker = None
        self.unsubscribe = subscribe(hass, self.on_interval, timedelta(minutes=15))

    def check(self):
        if self.closed or resolve(self.hass, self.source.entity_id) is not self.source:
            raise ValueError('native settlement source revoked')

    async def on_interval(self, observed):
        if self.closed:
            return 'disabled'
        if self.worker is not None:
            return 'busy'
        try:
            self.check()
            config = Engine(self.runtime.view.provider())
            if config.config['actual_source'] != self.source.entity_id:
                return 'deferred'
        except Exception:
            return 'unavailable'

        loop = asyncio.get_running_loop()

        async def verify_owner():
            self.check()

        def check_source():
            check = asyncio.run_coroutine_threadsafe(verify_owner(), loop)
            try:
                check.result(timeout=5)
            finally:
                check.cancel()

        async def run():
            try:
                return await self.runtime.ingest_native_settlements(
                    self.source, config.key, observed.isoformat(), check_source
                )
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
                if self.worker is not None:
                    await asyncio.shield(self.worker)


def attach(hass, runtime, source):
    from homeassistant.helpers.event import async_track_time_interval
    return NativeSettlementBridge(hass, runtime, source, async_track_time_interval)
