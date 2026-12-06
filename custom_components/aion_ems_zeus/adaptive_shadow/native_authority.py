"""Native entry-scoped attachment of independently provisioned authority readers.

Only trusted integration code may publish a binding in hass.data. Entry options
and Recorder observations cannot create authority. A protected local inbox
can also provision readers for an independent publisher.
"""
from dataclasses import dataclass

KEY = 'aion_ems_zeus_independent_authorities'

@dataclass(frozen=True)
class AuthorityBinding:
    entry_id: str
    finalization: object
    correction: object

    def __post_init__(self):
        if not isinstance(self.entry_id, str) or not self.entry_id or not callable(self.finalization) or not callable(self.correction):
            raise ValueError('invalid independent authority binding')


def resolve(hass, entry_id):
    bindings = hass.data.get(KEY, {})
    binding = bindings.get(entry_id)
    if binding is None:
        return None
    if not isinstance(binding, AuthorityBinding) or binding.entry_id != entry_id:
        raise ValueError('authority entry mismatch')
    return binding


async def configure_native_entry(registry, hass, core, entry):
    from .native_lifecycle import configure_shadow
    import logging
    try:
        binding = resolve(hass, entry.entry_id)
    except Exception:
        if core is not None:
            core.shadow_startup_issue = 'independent_authority_rejected'
        logging.getLogger(__name__).warning('Independent authority rejected; V2 retained', exc_info=True)
        return None
    if binding is None:
        return await configure_shadow(registry, hass, core, entry, authority_loader=provision_binding)
    return await configure_shadow(registry, hass, core, entry,
                                  trusted_reader=binding.finalization,
                                  correction_reader=binding.correction)


def provision_binding(hass, entry_id):
    from .authority_provisioning import provision
    from .provider_authority import provision_provider
    root = hass.config.path('.storage', 'aion_ems_zeus_authority')
    provider = provision_provider(hass, root, entry_id)
    return provider if provider is not None else provision(root, entry_id)
