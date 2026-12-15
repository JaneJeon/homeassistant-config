"""Camera preview served by the WittCam app."""

import logging

from homeassistant.components.camera import Camera

from .client import AppError

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([WittcamCamera(entry.runtime_data)])


class WittcamCamera(Camera):
    _attr_has_entity_name = True
    _attr_name = None
    _attr_should_poll = False
    _attr_frame_interval = 10.0

    def __init__(self, data):
        super().__init__()
        self.client = data.client
        self.status = data.status
        self._attr_unique_id = f"{data.mac}_camera"
        self._attr_device_info = data.device_info

    @property
    def available(self):
        return self.status.last_update_success

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(self.status.async_add_listener(self.async_write_ha_state))

    async def async_camera_image(self, width=None, height=None):
        try:
            return await self.client.async_snapshot()
        except AppError as err:
            _LOGGER.debug("WittCam preview failed: %s", err)
            return None
