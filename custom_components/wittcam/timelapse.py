"""Capture the WittCam on Green's clock, independently of camera viewers."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_change
from homeassistant.util import dt as dt_util

from .archive import Archive

_LOGGER = logging.getLogger(__name__)
_NOTIFICATION = "wittcam_timelapse"


async def async_start_timelapse(
    hass: HomeAssistant, snapshot: Callable[[], Awaitable[bytes]]
) -> Callable[[], Awaitable[None]]:
    """Start immediately and every five minutes. Return an asynchronous stop."""
    archive: Archive | None = None
    task: asyncio.Task | None = None
    last_error: str | None = ""  # Clear any restored notification on first success.

    async def tick(now: datetime) -> None:
        nonlocal archive, last_error
        errors = []
        try:
            if archive is None:
                archive = await hass.async_add_executor_job(
                    Archive,
                    Path(hass.config.path(".storage", "wittcam")),
                    Path(hass.config.media_dirs["local"]) / "WittCam",
                )
            jpeg = await snapshot()
            await hass.async_add_executor_job(archive.store_frame, now, jpeg)
        except Exception as err:
            errors.append(f"Capture: {err}")

        # Yesterday's frames can be encoded even if the camera is offline or
        # the pending-frame limit has paused new captures.
        try:
            if archive is not None:
                await hass.async_add_executor_job(archive.maintain, now)
        except Exception as err:
            errors.append(f"Archive: {err}")

        error = "\n".join(errors) or None
        if error != last_error:
            if error:
                _LOGGER.warning("WittCam time-lapse: %s", error)
                persistent_notification.async_create(
                    hass,
                    error,
                    title="WittCam time-lapse",
                    notification_id=_NOTIFICATION,
                )
            else:
                persistent_notification.async_dismiss(hass, _NOTIFICATION)
            last_error = error

    @callback
    def schedule(now: datetime) -> None:
        nonlocal task
        if task is None or task.done():
            task = hass.async_create_background_task(
                tick(dt_util.as_local(now)), "WittCam time-lapse"
            )

    unsubscribe = async_track_time_change(hass, schedule, minute="/5", second=0)
    schedule(dt_util.now())

    async def stop() -> None:
        unsubscribe()
        if task is not None:
            await asyncio.shield(task)

    return stop
