"""Submit export requests and display the app's progress."""

from datetime import datetime, time

import voluptuous as vol
from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv

from .client import AppError, AppStatus, ExportStatus, WittcamClient
from .const import DOMAIN

SERVICE_RENDER_TIMELAPSE = "render_timelapse"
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


def _time_field(value: object) -> str:
    if isinstance(value, str) and value.count(":") > 2:
        raise vol.Invalid("Enter a local time such as 09:00:00 without a timezone.")
    clock = cv.time(value)
    if clock.tzinfo is not None:
        raise vol.Invalid("Enter a local time without a timezone.")
    return clock.isoformat(timespec="seconds")


_FIELDS = vol.Schema(
    {
        vol.Required("start_date"): _date_field,
        vol.Optional("end_date"): _date_field,
        vol.Optional("start_time", default=time.min): _time_field,
        vol.Optional("end_time", default=time(23, 59, 59)): _time_field,
        vol.Optional("daily", default=False): cv.boolean,
    }
)


class WittcamNotifications:
    def __init__(self, hass: HomeAssistant, client: WittcamClient) -> None:
        self.hass = hass
        self.client = client
        self._last_error: str | None = (
            ""  # Clear the previous notification on a healthy status.
        )
        self._last_export: ExportStatus | None = None

    @callback
    def async_register(self) -> None:
        self.hass.services.async_register(
            DOMAIN, SERVICE_RENDER_TIMELAPSE, self.async_submit, schema=_FIELDS
        )

    async def async_submit(self, call: ServiceCall) -> None:
        try:
            job_id = await self.client.async_export(dict(call.data))
        except AppError as err:
            if err.status in (400, 409):
                raise ServiceValidationError(str(err)) from err
            raise HomeAssistantError(str(err)) from err

        self._last_export = ExportStatus(job_id, "queued", "Export queued.")
        self._async_notify_export(self._last_export.message)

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
            if previous and previous.state in ("queued", "running"):
                self._async_notify_export(
                    "The app stopped tracking the export before reporting a result."
                )
            return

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
