"""Camera entity backed by shared on-demand captures."""

from homeassistant.components.camera import Camera
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC
from homeassistant.helpers.entity import DeviceInfo

from .const import DOMAIN


async def async_setup_entry(hass, entry, async_add_entities):
    data = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([WittcamCamera(data.client, data.mac)])


class WittcamCamera(Camera):
    _attr_has_entity_name = True
    _attr_name = None
    _attr_should_poll = False
    _attr_frame_interval = 10.0
    _attr_content_type = "image/jpeg"

    def __init__(self, client, mac):
        super().__init__()
        self.client = client
        self._attr_available = client.available
        self._attr_unique_id = f"{mac}_camera"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, mac)},
            connections={(CONNECTION_NETWORK_MAC, mac)},
            name="WittCam",
            manufacturer="Ecowitt",
            model="HP10",
        )

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self._attr_available = self.client.available
        self.async_on_remove(self.client.listen(self._on_availability))

    def _on_availability(self, available):
        if self._attr_available != available:
            self._attr_available = available
            self.async_write_ha_state()

    async def async_camera_image(self, width=None, height=None):
        return await self.client.async_snapshot()
