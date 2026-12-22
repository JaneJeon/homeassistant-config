"""Submit export requests and display the app's progress."""

from datetime import datetime

import voluptuous as vol
from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.storage import Store

from .client import AppError, AppStatus, ExportStatus, WittcamClient
from .const import DOMAIN

SERVICE_RENDER_TIMELAPSE = "render_timelapse"
SERVICE_CANCEL_TIMELAPSE = "cancel_timelapse"
SERVICE_AVAILABLE_DAYS = "available_days"
_EXPORT_NOTIFICATION = "wittcam_export"
_TIMELAPSE_NOTIFICATION = "wittcam_timelapse"
_OPEN_CUSTOM_VIDEOS = (
    "[Open Custom videos](/media-browser/browser/app%2Cmedia-source%3A%2F%2Fmedia_source/"
    "%2Cmedia-source%3A%2F%2Fmedia_source%2Flocal%2FWittCam/"
    "%2Cmedia-source%3A%2F%2Fmedia_source%2Flocal%2FWittCam%2FCustom)"
)


def _date_field(value: object) -> str:
    day = cv.date(value)
    if isinstance(day, datetime):
        raise vol.Invalid("Enter a date without a time.")
    return day.isoformat()


_FIELDS = vol.Schema(
    {
        vol.Required("start_date"): _date_field,
        vol.Required("end_date"): _date_field,
        vol.Optional("daily", default=False): cv.boolean,
    },
    extra=vol.PREVENT_EXTRA,
)


_CANCEL_FIELDS = vol.Schema(
    {vol.Required("id"): vol.All(cv.string, vol.Match(r"^[0-9A-Za-z]+$"))},
    extra=vol.PREVENT_EXTRA,
)


class WittcamNotifications:
    def __init__(self, hass: HomeAssistant, client: WittcamClient) -> None:
        self.hass = hass
        self.client = client
        self._last_error: str | None = (
            ""  # Clear the previous notification on a healthy status.
        )
        self._last_export: ExportStatus | None = None
        # The app keeps reporting its last export. Announce each result only once, also
        # after a restart. The name .storage/wittcam is taken by the old photo archive.
        self._store: Store[dict[str, str]] = Store(
            hass, 1, f"{DOMAIN}_announced_export"
        )
        self._announced_id = ""

    async def async_load(self) -> None:
        if data := await self._store.async_load():
            self._announced_id = data["id"]

    @callback
    def async_register(self) -> None:
        self.hass.services.async_register(
            DOMAIN,
            SERVICE_RENDER_TIMELAPSE,
            self.async_submit,
            schema=_FIELDS,
            supports_response=SupportsResponse.OPTIONAL,
        )

        self.hass.services.async_register(
            DOMAIN,
            SERVICE_CANCEL_TIMELAPSE,
            self.async_cancel,
            schema=_CANCEL_FIELDS,
        )

        self.hass.services.async_register(
            DOMAIN,
            SERVICE_AVAILABLE_DAYS,
            self.async_available_days,
            schema=vol.Schema({}, extra=vol.PREVENT_EXTRA),
            supports_response=SupportsResponse.ONLY,
        )

    async def async_available_days(self, call: ServiceCall) -> dict:
        try:
            return await self.client.async_days()
        except AppError as err:
            raise HomeAssistantError(str(err)) from err

    async def async_submit(self, call: ServiceCall) -> dict:
        try:
            job_id = await self.client.async_export(dict(call.data))
        except AppError as err:
            if err.status in (400, 409):
                raise ServiceValidationError(str(err)) from err
            raise HomeAssistantError(str(err)) from err

        self._last_export = ExportStatus(job_id, "queued", "Export queued.")
        self._async_notify_export(self._last_export.message)
        await self._async_refresh()
        return {"id": job_id}

    async def async_cancel(self, call: ServiceCall) -> None:
        try:
            await self.client.async_cancel_export(call.data["id"])
        except AppError as err:
            if err.status == 409:
                raise ServiceValidationError(str(err)) from err
            raise HomeAssistantError(str(err)) from err
        finally:
            await self._async_refresh()

    async def _async_refresh(self) -> None:
        """Show the new state of an export without waiting for the next poll."""
        for entry in self.hass.config_entries.async_loaded_entries(DOMAIN):
            await entry.runtime_data.status.async_refresh()

    @callback
    def async_show_status(self, status: AppStatus) -> None:
        self.async_show_error(
            "\n".join(filter(None, (status.capture_error, status.archive_error)))
            or None
        )
        export = status.export
        if export == self._last_export:
            return
        previous = self._last_export
        self._last_export = export
        if export.state == "idle":
            if status.export_phase == "cancelled":
                persistent_notification.async_dismiss(self.hass, _EXPORT_NOTIFICATION)
            elif previous and previous.state in ("queued", "running"):
                self._async_notify_export(
                    "The app stopped tracking the export before reporting a result."
                )
            return

        if export.state in ("complete", "failed"):
            if export.id == self._announced_id:
                return
            self._announced_id = export.id
            self._store.async_delay_save(lambda: {"id": self._announced_id})

        message = export.message
        if export.state == "complete":
            message = f"{message}\n\n{_OPEN_CUSTOM_VIDEOS}"
        self._async_notify_export(message)

    @callback
    def async_show_error(self, message: str | None) -> None:
        if message == self._last_error:
            return
        self._last_error = message
        if message:
            persistent_notification.async_create(
                self.hass,
                message,
                title="WittCam time-lapse",
                notification_id=_TIMELAPSE_NOTIFICATION,
            )
        else:
            persistent_notification.async_dismiss(self.hass, _TIMELAPSE_NOTIFICATION)

    @callback
    def _async_notify_export(self, message: str) -> None:
        persistent_notification.async_create(
            self.hass,
            message,
            title="WittCam time-lapse export",
            notification_id=_EXPORT_NOTIFICATION,
        )
