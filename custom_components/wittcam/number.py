"""Image controls for Wittcam."""

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .client import CameraError, FIELDS
from .const import DOMAIN


async def async_setup_entry(hass, entry, async_add_entities):
    data = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            WittcamNumber(data.client, data.coordinator, data.mac, field)
            for field in FIELDS
        ]
    )


class WittcamNumber(CoordinatorEntity, NumberEntity):
    _attr_has_entity_name = True
    _attr_native_min_value = -2
    _attr_native_max_value = 2
    _attr_native_step = 1
    _attr_mode = NumberMode.SLIDER

    def __init__(self, client, coordinator, mac, field):
        super().__init__(coordinator)
        self.client = client
        self.field = field
        self._attr_name = field.capitalize()
        self._attr_unique_id = f"{mac}_{field}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, mac)},
            connections={(CONNECTION_NETWORK_MAC, mac)},
            name="WittCam",
            manufacturer="Ecowitt",
            model="HP10",
        )

    @property
    def native_value(self):
        return (self.coordinator.data or {}).get(self.field)

    async def async_set_native_value(self, value):
        if value != int(value):
            raise HomeAssistantError("Image level must be a whole number")
        try:
            actual = await self.client.async_set(self.field, int(value))
        except CameraError as err:
            await self.coordinator.async_request_refresh()
            raise HomeAssistantError(str(err)) from err
        self.coordinator.async_set_updated_data(actual)
