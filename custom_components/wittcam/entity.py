"""Shared behavior for WittCam image settings."""

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .client import CameraError


class WittcamSetting(CoordinatorEntity):
    _attr_has_entity_name = True

    def __init__(self, data, field, name):
        super().__init__(data.coordinator)
        self.client = data.client
        self.field = field
        self._attr_name = name
        self._attr_unique_id = f"{data.mac}_{field}"
        self._attr_device_info = data.device_info

    @property
    def setting_value(self):
        return (self.coordinator.data or {}).get(self.field)

    @property
    def available(self):
        return super().available and self.setting_value is not None

    async def async_set_setting(self, value):
        try:
            actual = await self.client.async_set(self.field, value)
        except CameraError as err:
            await self.coordinator.async_request_refresh()
            raise HomeAssistantError(str(err)) from err
        self.coordinator.async_set_updated_data(actual)
