"""Connect Home Assistant to the WittCam app."""

import asyncio
from dataclasses import dataclass
from datetime import timedelta
import logging

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import AppError, AppStatus, WittcamClient
from .const import CONF_API_TOKEN, DOMAIN
from .render import (
    SERVICE_AVAILABLE_DAYS,
    SERVICE_CANCEL_TIMELAPSE,
    SERVICE_RENDER_TIMELAPSE,
    WittcamNotifications,
)

_LOGGER = logging.getLogger(__name__)
PLATFORMS = [
    Platform.CAMERA,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]
CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema(
            {
                vol.Required(CONF_HOST): cv.string,
                vol.Required(CONF_API_TOKEN): vol.All(cv.string, vol.Length(min=1)),
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)


@dataclass
class WittcamData:
    client: WittcamClient
    coordinator: DataUpdateCoordinator
    status: DataUpdateCoordinator[AppStatus]
    mac: str
    device_info: DeviceInfo


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    if DOMAIN not in config:
        return True

    app = config[DOMAIN]
    client = WittcamClient(
        async_get_clientsession(hass), app[CONF_HOST], app[CONF_API_TOKEN]
    )
    notifications = WittcamNotifications(hass, client)
    await notifications.async_load()
    hass.data[DOMAIN] = notifications

    entries = hass.config_entries.async_entries(DOMAIN)
    if entries:
        # Preserve the config entry and its registry links while removing the old camera host.
        hass.config_entries.async_update_entry(entries[0], data={}, unique_id=DOMAIN)
    else:
        hass.async_create_task(
            hass.config_entries.flow.async_init(DOMAIN, context={"source": "import"})
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if (notifications := hass.data.get(DOMAIN)) is None:
        raise ConfigEntryError("Configure the WittCam app in configuration.yaml.")
    if not hass.services.has_service(DOMAIN, SERVICE_RENDER_TIMELAPSE):
        notifications.async_register()
    client = notifications.client
    try:
        mac = await client.async_mac()
    except AppError as err:
        notifications.async_show_error(str(err))
        raise ConfigEntryNotReady(str(err)) from err

    async def update_settings():
        try:
            return await client.async_settings()
        except AppError as err:
            raise UpdateFailed(str(err)) from err

    async def update_status():
        try:
            status = await client.async_status()
        except AppError as err:
            notifications.async_show_error(str(err))
            raise UpdateFailed(str(err)) from err
        notifications.async_show_status(status)
        return status

    coordinator = DataUpdateCoordinator(
        hass,
        _LOGGER,
        config_entry=entry,
        name="WittCam settings",
        update_method=update_settings,
        update_interval=timedelta(seconds=60),
    )
    status = DataUpdateCoordinator(
        hass,
        _LOGGER,
        config_entry=entry,
        name="WittCam status",
        update_method=update_status,
        update_interval=timedelta(seconds=15),
        always_update=False,
    )
    # Keep both surfaces usable when only one endpoint is unavailable.
    await asyncio.gather(coordinator.async_refresh(), status.async_refresh())
    # Job notifications should arrive even if every status entity is disabled.
    entry.async_on_unload(status.async_add_listener(lambda: None))
    entry.runtime_data = WittcamData(
        client,
        coordinator,
        status,
        mac,
        DeviceInfo(
            identifiers={(DOMAIN, mac)},
            connections={(CONNECTION_NETWORK_MAC, mac)},
            name="WittCam",
            manufacturer="Ecowitt",
            model="HP10",
        ),
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    hass.services.async_remove(DOMAIN, SERVICE_RENDER_TIMELAPSE)
    hass.services.async_remove(DOMAIN, SERVICE_CANCEL_TIMELAPSE)
    hass.services.async_remove(DOMAIN, SERVICE_AVAILABLE_DAYS)
    return True
