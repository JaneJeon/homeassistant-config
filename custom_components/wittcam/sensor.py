"""Last frame saved by the WittCam app."""

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.update_coordinator import CoordinatorEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([WittcamLastCapture(entry.runtime_data)])


class WittcamLastCapture(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True
    _attr_name = "Last capture"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, data):
        super().__init__(data.status)
        self._attr_unique_id = f"{data.mac}_last_capture"
        self._attr_device_info = data.device_info

    @property
    def native_value(self):
        status = self.coordinator.data
        return status.last_capture if status else None

    @property
    def extra_state_attributes(self):
        status = self.coordinator.data
        if status is None:
            return {}
        export = status.export
        return {
            "export_id": export.id,
            "export_state": export.state,
            "export_count": export.count,
            "export_message": export.message,
            "export_phase": status.export_phase,
            "latest_export_id": status.latest_export_id,
        }
