"""Register the Home Assistant action for a custom time-lapse."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, date, datetime, time, timedelta
from functools import partial

import voluptuous as vol
from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from .archive import ORIGINAL_RETENTION_DAYS, Archive, ArchiveError
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
_SERVICE = "render_timelapse"
_NOTIFICATION = "wittcam_export"
_OPEN_CUSTOM_VIDEOS = (
    "[Open Custom videos](/media-browser/browser/app%2Cmedia-source%3A%2F%2Fmedia_source/"
    "%2Cmedia-source%3A%2F%2Fmedia_source%2Flocal%2FWittCam/"
    "%2Cmedia-source%3A%2F%2Fmedia_source%2Flocal%2FWittCam%2FCustom)"
)


def _date_field(value: object) -> date:
    day = cv.date(value)
    if isinstance(day, datetime):
        raise vol.Invalid("Enter a date without a time.")
    return day


def _time_field(value: object) -> time:
    if isinstance(value, str) and value.count(":") > 2:
        raise vol.Invalid("Enter a local time such as 09:00:00 without a timezone.")
    clock = cv.time(value)
    if clock.tzinfo is not None:
        raise vol.Invalid("Enter a local time without a timezone.")
    return clock


_FIELDS = vol.Schema(
    {
        vol.Required("start_date"): _date_field,
        vol.Optional("end_date"): _date_field,
        vol.Optional("start_time", default=time.min): _time_field,
        vol.Optional("end_time", default=time.max): _time_field,
        vol.Optional("daily", default=False): cv.boolean,
    }
)


def _validate_fields(data: Mapping) -> dict:
    try:
        return _FIELDS(dict(data))
    except vol.Invalid as err:
        raise ServiceValidationError(str(err)) from err


def _range(data: Mapping) -> tuple[datetime, datetime]:
    first_day = data["start_date"]
    last_day = data.get("end_date", first_day)
    first_time = data["start_time"]
    last_time = data["end_time"]
    if (first_day, first_time) > (last_day, last_time):
        raise ServiceValidationError("The end must be on or after the start.")
    if (last_day - first_day).days > ORIGINAL_RETENTION_DAYS:
        raise ServiceValidationError("The start and end dates must be at most 365 days apart.")

    today = dt_util.now().date()
    oldest = today - timedelta(days=ORIGINAL_RETENTION_DAYS)
    if first_day < oldest or last_day > today:
        raise ServiceValidationError(f"Choose dates from {oldest} through {today}.")

    zone = dt_util.get_default_time_zone()
    start = datetime.combine(first_day, first_time, zone).replace(fold=0)
    end = datetime.combine(last_day, last_time, zone).replace(fold=1)
    # Include both occurrences of a repeated local hour. Reject times skipped by a clock change.
    for endpoint in (start, end):
        if endpoint.astimezone(UTC).astimezone(zone).replace(tzinfo=None) != endpoint.replace(
            tzinfo=None
        ):
            raise ServiceValidationError(f"{endpoint:%Y-%m-%d %H:%M:%S} did not occur in {zone}.")
    return start, end


@callback
def async_register_render_action(
    hass: HomeAssistant,
    get_archive: Callable[[], Awaitable[Archive | None]],
    encoder_lock: asyncio.Lock,
) -> Callable[[], asyncio.Task[None] | None]:
    """Register the action and return a function that removes it."""
    export: asyncio.Task[None] | None = None
    stopped = False

    @callback
    def notify(message: str) -> None:
        persistent_notification.async_create(
            hass, message, title="WittCam time-lapse export", notification_id=_NOTIFICATION
        )

    async def render(start: datetime, end: datetime, daily: bool, interval: str) -> None:
        cancelled = f"Export cancelled because WittCam unloaded.\n\n{interval}"
        try:
            archive = await get_archive()
            async with encoder_lock:
                if stopped:
                    notify(cancelled)
                    return
                if archive is None:
                    raise ArchiveError("The archive is unavailable. Try again after it initializes.")
                notify(f"Rendering the export.\n\n{interval}")
                count = await hass.async_add_executor_job(
                    partial(archive.render_range, start, end, daily=daily)
                )
            if count <= 0:
                raise ArchiveError("No daylight photos were found in this range.")
        except (ArchiveError, OSError) as err:
            notify(cancelled if stopped else f"Export failed. {err}\n\n{interval}")
            return
        except Exception:
            _LOGGER.exception("Unexpected error exporting a WittCam time-lapse")
            notify(f"Export failed. See the Home Assistant log for details.\n\n{interval}")
            return

        skipped = (end.date() - start.date()).days + 1 - count if daily else 0
        skipped_dates = "date" if skipped == 1 else "dates"
        skipped_text = (
            f"\n\nSkipped {skipped} {skipped_dates} with no daylight photos." if skipped > 0 else ""
        )
        photos = "photo" if count == 1 else "photos"
        notify(
            f"Exported {count} {photos} to Custom → Latest.mp4.\n\n{interval}"
            f"{skipped_text}\n\n{_OPEN_CUSTOM_VIDEOS}"
        )

    @callback
    def handle(call: ServiceCall) -> None:
        nonlocal export
        if stopped:
            raise ServiceValidationError("WittCam is unloading.")
        if export is not None and not export.done():
            raise ServiceValidationError("A WittCam export is already queued or running.")
        start, end = _range(call.data)
        interval = (
            f"{start:%Y-%m-%d %H:%M:%S} through {end:%Y-%m-%d %H:%M:%S}"
            f" ({hass.config.time_zone})."
        )
        notify(f"Export queued.\n\n{interval}")
        export = hass.async_create_background_task(
            render(start, end, call.data["daily"], interval), "WittCam time-lapse export"
        )

    hass.services.async_register(DOMAIN, _SERVICE, handle, schema=_validate_fields)

    @callback
    def remove() -> asyncio.Task[None] | None:
        nonlocal stopped
        stopped = True
        hass.services.async_remove(DOMAIN, _SERVICE)
        return export

    return remove
