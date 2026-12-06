"""Config flow for AION EMS."""

from __future__ import annotations

import logging

import voluptuous as vol

from homeassistant import config_entries

from .const import DOMAIN, NAME, CONF_DEVELOPER_MODE
from .adaptive_shadow.configuration_error import ShadowConfigurationError
from .adaptive_shadow.engine import valid
from .adaptive_shadow.native_extract import KEY, refresh_entry
from .adaptive_shadow.native_config import NativeConfig
from types import SimpleNamespace

_LOGGER = logging.getLogger(__name__)


class AionConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """AION EMS config flow."""

    VERSION = 2

    @staticmethod
    def async_get_options_flow(config_entry):
        return AionShadowOptionsFlow()

    async def async_step_user(self, user_input=None):
        """Handle user setup."""
        errors = {}

        if user_input is not None:
            await self.async_set_unique_id(DOMAIN)
            self._abort_if_unique_id_configured()
            return self.async_create_entry(title=NAME, data=user_input)

        schema = vol.Schema({
            vol.Optional(CONF_DEVELOPER_MODE, default=False): bool,
        })
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

class AionShadowOptionsFlow(config_entries.OptionsFlow):
    """Opt in to collection without granting forecast promotion."""

    async def async_step_init(self, user_input=None):
        entry = self.config_entry
        saved = entry.options.get(KEY, {})
        errors = {}
        if user_input is not None:
            options = dict(entry.options)
            if user_input["enabled"] is not True:
                options[KEY] = {**saved, "enabled": False, "provisional_enabled": False}
                return self.async_create_entry(title="", data=options)
            core = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)
            try:
                if core is None:
                    raise ShadowConfigurationError("shadow_core_unavailable", "Zeus is not loaded")
                if user_input["pv_source_verified"] is not True:
                    raise ShadowConfigurationError("shadow_pv_confirmation_required", "PV source confirmation required")
                limit = user_input.get("solar_limit_w")
                if not valid(limit) or not limit:
                    raise ShadowConfigurationError("shadow_power_limit_invalid", "positive solar projection limit required")
                arrays = core.registry.data.get("home_settings", {}).get("pv_arrays")
                if not arrays:
                    raise ShadowConfigurationError("shadow_geometry_missing", "no saved PV arrays")
                fields = ("capacity_kwp", "azimuth_deg", "tilt_deg")
                if not isinstance(arrays, list) or any(
                    not isinstance(array, dict) or not all(key in array for key in fields) for array in arrays
                ):
                    raise ShadowConfigurationError("shadow_geometry_invalid", "invalid saved PV arrays")
                options[KEY] = {
                    "entry_id": entry.entry_id,
                    "enabled": True,
                    "provisional_enabled": True,
                    "pv_source_verified": True,
                    "pv_source": core.energy_mapping.mappings.get("solar_energy_total"),
                    "arrays": [{key: array[key] for key in fields} for array in arrays],
                    "model": saved.get("model") or "v2",
                    "battery_present": user_input["battery_present"],
                    "solar_limit_w": limit,
                }
                proposed = SimpleNamespace(entry_id=entry.entry_id, options=options)
                refresh_entry(NativeConfig(entry.entry_id), core, proposed)
            except ShadowConfigurationError as exc:
                errors["base"] = exc.code
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
                _LOGGER.warning("Unable to validate saved shadow configuration", exc_info=True)
                errors["base"] = "shadow_configuration_invalid"
            else:
                return self.async_create_entry(title="", data=options)
        schema = vol.Schema({
            vol.Required("enabled", default=saved.get("enabled") is True): bool,
            vol.Required("pv_source_verified", default=saved.get("pv_source_verified") is True): bool,
            vol.Required("battery_present", default=saved.get("battery_present") is True): bool,
            vol.Optional("solar_limit_w", description={"suggested_value": saved["solar_limit_w"]}
                         if "solar_limit_w" in saved else None): vol.All(vol.Coerce(float), vol.Range(min=1)),
        })
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
