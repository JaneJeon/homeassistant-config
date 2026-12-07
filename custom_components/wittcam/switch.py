"""WittCam horizontal mirror and vertical flip controls."""

from homeassistant.components.switch import SwitchEntity

from .const import DOMAIN
from .entity import WittcamSetting


async def async_setup_entry(hass, entry, async_add_entities):
    data = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            WittcamOrientation(data, "h_mirror", "Mirror horizontally"),
            WittcamOrientation(data, "v_flip", "Flip vertically"),
        ]
    )


class WittcamOrientation(WittcamSetting, SwitchEntity):
    @property
    def is_on(self):
        value = self.setting_value
        return bool(value) if value is not None else None

    async def async_turn_on(self, **kwargs):
        await self.async_set_setting(1)

    async def async_turn_off(self, **kwargs):
        await self.async_set_setting(0)
