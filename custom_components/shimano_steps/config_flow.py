"""Set up Shimano STEPS through Bluetooth discovery or a supplied address."""

from __future__ import annotations

import re
from typing import Any

from habluetooth import BluetoothServiceInfoBleak
import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import callback

from .const import CONF_AUTO_DIAGNOSTICS, CONF_PASSKEY, DEFAULT_PASSKEY, DOMAIN


class ShimanoStepsConfigFlow(ConfigFlow, domain=DOMAIN):
    """Create one entry per bike."""

    VERSION = 1
    _address: str

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> ShimanoDiagnosticsOptions:
        """Configure the battery diagnostic read."""
        return ShimanoDiagnosticsOptions()

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        self._address = discovery_info.address.upper()
        await self.async_set_unique_id(self._address)
        self._abort_if_unique_id_configured()
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(
                title="Shimano STEPS", data={CONF_ADDRESS: self._address}
            )
        return self.async_show_form(step_id="confirm")

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            address = user_input[CONF_ADDRESS].strip().upper().replace("-", ":")
            if re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", address):
                await self.async_set_unique_id(address)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title="Shimano STEPS", data={CONF_ADDRESS: address}
                )
            errors[CONF_ADDRESS] = "invalid_address"
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required(CONF_ADDRESS): str}),
            errors=errors,
        )


class ShimanoDiagnosticsOptions(OptionsFlowWithReload):
    """Configure the passkey and schedule for the battery diagnostic read."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            passkey = user_input[CONF_PASSKEY].strip()
            if re.fullmatch(r"[0-9]{6}", passkey):
                return self.async_create_entry(data={**user_input, CONF_PASSKEY: passkey})
            errors[CONF_PASSKEY] = "invalid_passkey"
        schema = vol.Schema(
            {
                vol.Required(CONF_PASSKEY, default=DEFAULT_PASSKEY): str,
                vol.Required(CONF_AUTO_DIAGNOSTICS, default=False): bool,
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                schema, user_input or self.config_entry.options
            ),
            errors=errors,
        )
