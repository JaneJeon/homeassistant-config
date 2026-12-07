"""Automatically import the configured camera."""

from homeassistant import config_entries
from homeassistant.const import CONF_HOST

from .const import DOMAIN


class WittcamFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_import(self, user_input):
        await self.async_set_unique_id(user_input[CONF_HOST])
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title="WittCam", data=user_input)
