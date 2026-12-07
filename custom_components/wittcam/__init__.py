"""WittCam camera integration."""

from dataclasses import dataclass
from datetime import timedelta
import logging
from collections.abc import Awaitable, Callable

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import CameraError, WittcamClient
from .const import DOMAIN
from .timelapse import async_start_timelapse

_LOGGER = logging.getLogger(__name__)
PLATFORMS = [Platform.CAMERA, Platform.NUMBER, Platform.SELECT, Platform.SWITCH]
CONFIG_SCHEMA = vol.Schema(
    {DOMAIN: vol.Schema({vol.Required(CONF_HOST): cv.string})}, extra=vol.ALLOW_EXTRA
)


@dataclass
class WittcamData:
    client: WittcamClient
    coordinator: DataUpdateCoordinator
    mac: str
    device_info: DeviceInfo
    stop_timelapse: Callable[[], Awaitable[None]]
    unsubscribe_stop: Callable[[], None]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    if DOMAIN not in config:
        return True
    entries = hass.config_entries.async_entries(DOMAIN)
    if entries:
        entry = entries[0]
        if entry.data.get(CONF_HOST) != config[DOMAIN][CONF_HOST]:
            hass.config_entries.async_update_entry(entry, data=config[DOMAIN])
    else:
        hass.async_create_task(
            hass.config_entries.flow.async_init(
                DOMAIN, context={"source": "import"}, data=config[DOMAIN]
            )
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    client = WittcamClient(async_get_clientsession(hass), entry.data[CONF_HOST])
    try:
        mac = await client.async_mac()
    except CameraError as err:
        raise ConfigEntryNotReady(str(err)) from err

    async def update():
        try:
            return await client.async_settings()
        except CameraError as err:
            raise UpdateFailed(str(err)) from err

    coordinator = DataUpdateCoordinator(
        hass,
        _LOGGER,
        name="WittCam settings",
        update_method=update,
        update_interval=timedelta(seconds=60),
    )
    # The camera remains usable if only the settings endpoint is unavailable.
    await coordinator.async_refresh()
    stop_timelapse = await async_start_timelapse(hass, client.async_snapshot)

    async def on_stop(_event):
        await stop_timelapse()

    unsubscribe = hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, on_stop)
    device_info = DeviceInfo(
        identifiers={(DOMAIN, mac)},
        connections={(CONNECTION_NETWORK_MAC, mac)},
        name="WittCam",
        manufacturer="Ecowitt",
        model="HP10",
    )
    data = WittcamData(
        client, coordinator, mac, device_info, stop_timelapse, unsubscribe
    )
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = data
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except BaseException:
        unsubscribe()
        await stop_timelapse()
        hass.data[DOMAIN].pop(entry.entry_id, None)
        raise
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        data = hass.data[DOMAIN].pop(entry.entry_id)
        data.unsubscribe_stop()
        await data.stop_timelapse()
        return True
    return False
