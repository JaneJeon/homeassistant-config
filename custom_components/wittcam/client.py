"""Client for the WittCam app's internal API."""

import asyncio
import re
from dataclasses import dataclass
from datetime import date, datetime

import aiohttp
from homeassistant.util.dt import parse_datetime

from .const import SETTING_VALUES

_TIMEOUT = aiohttp.ClientTimeout(total=20)
_MAX_FRAME_BYTES = 8 * 1024 * 1024
_EXPORT_STATES = ("idle", "queued", "running", "complete", "failed")


class AppError(Exception):
    """The app could not complete a request."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class ExportStatus:
    id: str
    state: str
    message: str
    count: int = 0


@dataclass(frozen=True)
class AppStatus:
    last_capture: datetime | None
    capture_error: str | None
    archive_error: str | None
    export: ExportStatus
    export_phase: str  # The export's state, or "waiting" or "cancelled".
    latest_export_id: str  # The export that Custom → Latest.mp4 holds, if any.


class WittcamClient:
    def __init__(self, session: aiohttp.ClientSession, host: str, token: str) -> None:
        self._session = session
        self._origin = f"http://{host}"
        self._headers = {"Authorization": f"Bearer {token}"}
        self._settings_lock = asyncio.Lock()
        self._status_lock = asyncio.Lock()

    async def _request(self, method, path, **kwargs):
        try:
            async with self._session.request(
                method,
                self._origin + path,
                timeout=_TIMEOUT,
                allow_redirects=False,
                headers=self._headers,
                **kwargs,
            ) as response:
                if not 200 <= response.status < 300:
                    message = f"The WittCam app returned HTTP {response.status}."
                    if response.content_type == "application/json":
                        error = await response.json()
                        if isinstance(error, dict) and isinstance(
                            error.get("error"), str
                        ):
                            message = error["error"]
                    raise AppError(message, response.status)

                if path == "/v1/snapshot":
                    if response.content_type != "image/jpeg":
                        raise AppError("The WittCam app did not return a JPEG.")
                    data = bytearray()
                    async for chunk in response.content.iter_chunked(65536):
                        data.extend(chunk)
                        if len(data) > _MAX_FRAME_BYTES:
                            raise AppError(
                                "The WittCam app returned a frame that is too large."
                            )
                    if not data:
                        raise AppError("The WittCam app returned an empty frame.")
                    return bytes(data)

                if response.status == 204:
                    return {}
                data = await response.json()
                if not isinstance(data, dict):
                    raise AppError("The WittCam app returned invalid data.")
                return data
        except (aiohttp.ClientConnectionError, TimeoutError):
            raise AppError("Could not reach the WittCam app.") from None
        except (aiohttp.ClientError, ValueError):
            raise AppError("The WittCam app returned an invalid response.") from None

    async def async_mac(self) -> str:
        data = await self._request("GET", "/v1/camera")
        mac = data.get("mac")
        if not isinstance(mac, str) or not re.fullmatch(
            r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac
        ):
            raise AppError("The WittCam app did not report a valid camera MAC address.")
        return mac

    async def async_snapshot(self) -> bytes:
        return await self._request("GET", "/v1/snapshot")

    async def async_settings(self) -> dict[str, int]:
        async with self._settings_lock:
            return self._validated_settings(await self._request("GET", "/v1/settings"))

    async def async_set(self, field: str, value: int) -> dict[str, int]:
        async with self._settings_lock:
            data = await self._request(
                "PUT", "/v1/settings", json={"field": field, "value": value}
            )
            return self._validated_settings(data)

    @staticmethod
    def _validated_settings(data: dict) -> dict[str, int]:
        return {
            field: value
            for field, value in data.items()
            if type(value) is int and value in SETTING_VALUES.get(field, ())
        }

    async def async_status(self) -> AppStatus:
        async with self._status_lock:
            data = await self._request("GET", "/v1/status")
        try:
            last_capture = data["last_capture"]
            if last_capture is not None:
                last_capture = parse_datetime(last_capture, raise_on_error=True)
                if last_capture is None or last_capture.utcoffset() is None:
                    raise ValueError
            capture_error = data["capture_error"]
            archive_error = data["archive_error"]
            if any(
                value is not None and not isinstance(value, str)
                for value in (capture_error, archive_error)
            ):
                raise ValueError
            export = ExportStatus(**data["export"])
            if (
                not isinstance(export.id, str)
                or not isinstance(export.message, str)
                or type(export.count) is not int
                or export.state not in _EXPORT_STATES
            ):
                raise ValueError
            # App versions before 1.3.0 report neither of these.
            phase = data.get("export_phase", export.state)
            if phase not in (*_EXPORT_STATES, "waiting", "cancelled"):
                raise ValueError
            if "latest_export" in data:
                latest = data["latest_export"]
                latest_id = latest["id"] if latest is not None else ""
            else:
                latest_id = export.id if export.state == "complete" else ""
            if not isinstance(latest_id, str):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise AppError("The WittCam app returned an invalid status.") from None
        return AppStatus(
            last_capture, capture_error, archive_error, export, phase, latest_id
        )

    async def async_days(self) -> dict:
        data = await self._request("GET", "/v1/days")
        days = data.get("days")
        if (
            not isinstance(data.get("timezone"), str)
            or not data["timezone"]
            or not isinstance(days, dict)
        ):
            raise AppError("The WittCam app returned invalid available days.")
        try:
            for day, count in days.items():
                if (
                    not isinstance(day, str)
                    or date.fromisoformat(day).isoformat() != day
                ):
                    raise ValueError
                if type(count) is not int or count <= 0:
                    raise ValueError
        except ValueError:
            raise AppError("The WittCam app returned invalid available days.") from None
        recovered = data.get("recovered_days", [])
        if (
            not isinstance(recovered, list)
            or any(not isinstance(day, str) or day not in days for day in recovered)
            or len(set(recovered)) != len(recovered)
        ):
            raise AppError("The WittCam app returned invalid available days.")
        result = {"timezone": data["timezone"], "days": days}
        if recovered:
            result["recovered_days"] = recovered
        return result

    async def async_export(self, fields: dict) -> str:
        async with self._status_lock:
            result = await self._request("POST", "/v1/calendar-exports", json=fields)
        if not isinstance(job_id := result.get("id"), str) or not job_id:
            raise AppError("The WittCam app did not return an export ID.")
        return job_id

    async def async_cancel_export(self, job_id: str) -> None:
        async with self._status_lock:
            await self._request("DELETE", f"/v1/exports/{job_id}")
