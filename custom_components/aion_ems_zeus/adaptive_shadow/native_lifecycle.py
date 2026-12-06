"""Explicit native startup boundary; never enables official adaptive output."""
import logging

_LOGGER = logging.getLogger(__name__)

async def start_shadow(registry, hass, root, entry_id, provider, *, enabled=False):
    if enabled is not True or not registry.contains(entry_id):
        return None
    try:
        return await registry.activate(hass, root, entry_id, provider, enabled=True)
    except Exception:
        _LOGGER.warning('Experimental forecast startup failed; V2 retained', exc_info=True)
        return None

async def configure_shadow(registry, hass, core, entry, *,
                           trusted_reader=None, correction_reader=None, authority_loader=None):
    """Start from verified options; schedule only with an injected authority."""
    from .configuration_error import ShadowConfigurationError
    from .native_config import NativeConfig
    from .native_extract import refresh_entry
    provider = NativeConfig(entry.entry_id)
    if core is not None:
        core.shadow_startup_issue = None
    try:
        if not refresh_entry(provider, core, entry):
            return None
        root = hass.config.path('.storage', 'aion_ems_zeus_adaptive')
        native_source = None
        if authority_loader is not None:
            initial = provider()
            binding = await hass.async_add_executor_job(authority_loader, hass, entry.entry_id)
            if not refresh_entry(provider, core, entry) or provider() != initial:
                raise ValueError('configuration changed during authority provisioning')
            if binding is not None:
                trusted_reader, correction_reader = binding.finalization, binding.correction
            else:
                from .ha_native_settlement import resolve
                native_source = resolve(hass, initial['actual_source'])
        if correction_reader is not None and (not callable(correction_reader) or not callable(trusted_reader)):
            raise ValueError("independent finalization and correction readers required")
        runtime = await start_shadow(registry, hass, root, entry.entry_id, provider, enabled=True)
        if runtime is not None and trusted_reader is not None:
            from .finalization_producer import FinalizationProducer
            from .native_finalization import FinalizationMailbox
            from .measurement_provenance import Mapping
            def mapping():
                cfg = provider()
                return Mapping(cfg['site'], cfg['actual_source'], cfg['mapping_revision'],
                               'energy', 'total_increasing', 'solar_production')
            try:
                if not callable(trusted_reader):
                    raise ValueError('invalid finalization authority')
                producer = FinalizationProducer(FinalizationMailbox(), provider, mapping, trusted_reader)
                if correction_reader is None:
                    registry.attach_recorder(entry.entry_id, producer)
                else:
                    registry.attach_recorder(entry.entry_id, producer, correction_reader=correction_reader)
            except Exception:
                provider.invalidate()
                await registry.close(entry.entry_id)
                raise
        if runtime is not None and native_source is not None:
            try:
                registry.attach_native_settlement(entry.entry_id, native_source)
            except Exception:
                provider.invalidate()
                await registry.close(entry.entry_id)
                raise
        return runtime
    except Exception as exc:
        provider.invalidate()
        issue = exc.code if isinstance(exc, ShadowConfigurationError) else 'runtime_activation_failed'
        if core is not None:
            core.shadow_startup_issue = issue
        if issue in ('shadow_pv_unavailable', 'shadow_pv_invalid_reading'):
            _LOGGER.debug('Waiting for the mapped PV sensor before activating shadow collection')
        else:
            _LOGGER.warning('Experimental configuration rejected; V2 retained', exc_info=True)
        return None

async def revoke_shadow(registry, entry_id):
    """Configuration updates stop shadow operation until a fresh entry setup."""
    await registry.close(entry_id)
    if not registry.contains(entry_id):
        registry.register(entry_id)
