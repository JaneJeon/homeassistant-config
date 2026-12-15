"""Capture the WittCam on Green's clock, independently of camera viewers."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path

from astral import Observer
from astral.sun import sunrise, sunset
from homeassistant.components import persistent_notification
from homeassistant.components.sun.const import STATE_ABOVE_HORIZON, STATE_BELOW_HORIZON
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from .archive import FRAME_INTERVAL_SECONDS, Archive, ArchiveError
from .render import async_register_render_action

_LOGGER = logging.getLogger(__name__)
_NOTIFICATION = "wittcam_timelapse"
_MAINTENANCE_RETRY = timedelta(hours=1)


def _daylight(hass: HomeAssistant, day: date) -> tuple[datetime, datetime]:
    """Return solar events for the date in Home Assistant's configured timezone."""
    config = hass.config
    observer = Observer(config.latitude, config.longitude, config.elevation)
    zone = dt_util.get_default_time_zone()
    try:
        # Astral needs the local timezone to find the local day's events.
        # In California, for example, a sunset can occur the next UTC day.
        return sunrise(observer, day, zone), sunset(observer, day, zone)
    except ValueError as err:
        raise ArchiveError(f"Could not determine sunrise and sunset for {day}: {err}") from err


async def async_start_timelapse(
    hass: HomeAssistant, snapshot: Callable[[], Awaitable[bytes]]
) -> Callable[[], Awaitable[None]]:
    """Start at Home Assistant startup and every five minutes."""
    daylight = partial(_daylight, hass)
    archive: Archive | None = None
    initialization: asyncio.Task[None] | None = None
    capture_task: asyncio.Task[None] | None = None
    capture_day: date | None = None
    maintenance_task: asyncio.Task[None] | None = None
    maintenance_day: date | None = None
    retry_at: datetime | None = None
    encoder_lock = asyncio.Lock()

    sun_error: str | None = None
    capture_error: str | None = None
    migration_failure: tuple[date, str] | None = None
    archive_error: str | None = None
    last_notification: str | None = ""  # Dismiss any restored notification on success.
    stopped = False
    export_task: asyncio.Task[None] | None = None
    unsubscribe: Callable[[], None] | None = None

    @callback
    def update_notification() -> None:
        nonlocal last_notification
        migration_error = migration_failure[1] if migration_failure is not None else None
        message = "\n".join(
            error for error in (sun_error, capture_error, migration_error, archive_error) if error
        ) or None
        if message == last_notification:
            return
        if message:
            _LOGGER.warning("WittCam time-lapse: %s", message)
            persistent_notification.async_create(
                hass, message, title="WittCam time-lapse", notification_id=_NOTIFICATION
            )
        else:
            persistent_notification.async_dismiss(hass, _NOTIFICATION)
        last_notification = message

    async def initialize(now: datetime) -> None:
        nonlocal archive, migration_failure, archive_error
        try:
            new_archive = await hass.async_add_executor_job(
                partial(
                    Archive,
                    Path(hass.config.path(".storage", "wittcam")),
                    Path(hass.config.media_dirs["local"]) / "WittCam",
                    daylight=daylight,
                )
            )
        except Exception as err:
            archive_error = f"Archive initialization: {err}"
            update_notification()
            return

        try:
            await hass.async_add_executor_job(new_archive.migrate_legacy, now)
        except Exception as err:
            migration_failure = now.date(), f"Archive: {err}"
        archive = new_archive

    async def get_archive() -> Archive | None:
        if initialization is not None:
            await asyncio.shield(initialization)
        return archive

    async def capture(now: datetime, startup: bool) -> None:
        nonlocal sun_error, capture_error
        current_archive = await get_archive()
        if stopped:
            return

        state = hass.states.get("sun.sun")
        sun_state = state.state if state is not None else "missing"
        if sun_state not in (STATE_ABOVE_HORIZON, STATE_BELOW_HORIZON):
            sun_error = f"Capture skipped because sun.sun is {sun_state}."
        else:
            sun_error = None

        if startup and sun_state == STATE_ABOVE_HORIZON:
            # Do not label an after-sunrise photo with a slot that began before sunrise.
            try:
                rising, _ = daylight(now.date())
            except ArchiveError:
                pass  # The live sun entity still determines capture in polar daylight.
            else:
                slot = int(now.timestamp()) // FRAME_INTERVAL_SECONDS * FRAME_INTERVAL_SECONDS
                if slot < rising.timestamp() <= now.timestamp():
                    update_notification()
                    return

        if current_archive is not None and sun_state == STATE_ABOVE_HORIZON:
            try:
                jpeg = await snapshot()
                await hass.async_add_executor_job(current_archive.store_frame, now, jpeg)
            except Exception as err:
                capture_error = f"Capture: {err}"
            else:
                capture_error = None
        update_notification()

    async def maintain(now: datetime, previous_capture: asyncio.Task[None] | None) -> None:
        nonlocal archive_error, migration_failure, retry_at
        current_archive = await get_archive()
        if previous_capture is not None:
            await asyncio.shield(previous_capture)
        if stopped:
            return

        if current_archive is not None:
            try:
                async with encoder_lock:
                    if stopped:
                        return
                    await hass.async_add_executor_job(current_archive.maintain, now)
            except Exception as err:
                if stopped:
                    return
                archive_error = f"Archive: {err}"
            else:
                archive_error = None
            # From the next day onward, maintenance retries these imports and
            # reports any remaining failures itself.
            if migration_failure is not None and migration_failure[0] < now.date():
                migration_failure = None

        retry_at = (
            max(dt_util.as_utc(now), dt_util.utcnow()) + _MAINTENANCE_RETRY
            if archive_error is not None
            else None
        )
        update_notification()

    @callback
    def schedule(now: datetime, *, startup: bool = False) -> None:
        nonlocal initialization, capture_task, capture_day, maintenance_task, maintenance_day
        if stopped:
            return
        now = dt_util.as_local(now)
        day = now.date()
        capture_running = capture_task is not None and not capture_task.done()
        if (maintenance_task is None or maintenance_task.done()) and (
            maintenance_day != day or (retry_at is not None and now >= retry_at)
        ):
            maintenance_day = day
            if archive is None:
                initialization = hass.async_create_background_task(
                    initialize(now), "WittCam archive initialization"
                )
            # A capture already running from yesterday must finish before encoding it.
            previous_capture = (
                capture_task
                if capture_running and capture_day is not None and capture_day < day
                else None
            )
            maintenance_task = hass.async_create_background_task(
                maintain(now, previous_capture), "WittCam archive maintenance"
            )
        if not capture_running:
            capture_day = day
            capture_task = hass.async_create_background_task(capture(now, startup), "WittCam capture")

    @callback
    def start(_hass: HomeAssistant) -> None:
        nonlocal unsubscribe
        if not stopped:
            unsubscribe = async_track_time_change(hass, schedule, minute="/5", second=0)
            schedule(dt_util.now(), startup=True)

    remove_render_action = async_register_render_action(hass, get_archive, encoder_lock)
    cancel_start = async_at_started(hass, start)

    async def stop() -> None:
        nonlocal stopped, export_task
        if not stopped:
            stopped = True
            export_task = remove_render_action()
            if archive is not None:
                archive.stop_encoding()
            cancel_start()
            if unsubscribe is not None:
                unsubscribe()
        tasks = (
            task
            for task in (initialization, capture_task, maintenance_task, export_task)
            if task is not None
        )
        await asyncio.shield(asyncio.gather(*tasks))

    return stop
