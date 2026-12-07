"""WittCam brightness, contrast, and saturation controls."""

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.exceptions import HomeAssistantError

from .client import IMAGE_LEVEL_FIELDS
from .const import DOMAIN
from .entity import WittcamSetting


async def async_setup_entry(hass, entry, async_add_entities):
    data = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [WittcamNumber(data, field, field.capitalize()) for field in IMAGE_LEVEL_FIELDS]
    )


class WittcamNumber(WittcamSetting, NumberEntity):
    _attr_native_min_value = -2
    _attr_native_max_value = 2
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX

    @property
    def native_value(self):
        return self.setting_value

    async def async_set_native_value(self, value):
        if value != int(value):
            raise HomeAssistantError("Image level must be a whole number")
        await self.async_set_setting(int(value))
