"""WittCam resolution control."""

from homeassistant.components.select import SelectEntity

from .client import RESOLUTION_LABELS
from .const import DOMAIN
from .entity import WittcamSetting

_RESOLUTION_CODES = {label: code for code, label in RESOLUTION_LABELS.items()}


async def async_setup_entry(hass, entry, async_add_entities):
    data = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([WittcamResolution(data, "resolution", "Resolution")])


class WittcamResolution(WittcamSetting, SelectEntity):
    _attr_options = list(_RESOLUTION_CODES)

    @property
    def current_option(self):
        return RESOLUTION_LABELS.get(self.setting_value)

    async def async_select_option(self, option):
        await self.async_set_setting(_RESOLUTION_CODES[option])
