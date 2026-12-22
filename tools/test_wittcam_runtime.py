"""Run the integration and calendar actions against an authenticated app API."""

import asyncio
import json
from io import BytesIO
from pathlib import Path
import re
import shutil
import sys
import tempfile
from types import MappingProxyType
import unittest
from unittest.mock import patch

from PIL import Image
from aiohttp import web
from aiohttp.resolver import ThreadedResolver
from homeassistant import bootstrap, config_entries, loader
from homeassistant.components import camera, persistent_notification
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry, entity_registry
from homeassistant.util.yaml import Secrets, load_yaml
import orjson
import voluptuous as vol


REPO = Path("/repo")
TOKEN = "wittcam-test-token"
MAC = "aa:bb:cc:dd:ee:ff"
ENTITY_IDS = {
    "camera.wittcam",
    "number.wittcam_brightness",
    "number.wittcam_contrast",
    "number.wittcam_saturation",
    "select.wittcam_resolution",
    "sensor.wittcam_last_capture",
    "switch.wittcam_flip_vertically",
    "switch.wittcam_mirror_horizontally",
}
with BytesIO() as image:
    Image.new("RGB", (16, 16), color="green").save(image, format="JPEG")
    JPEG = image.getvalue()


class FakeWittcamApp:
    def __init__(self):
        self.offline = False
        self.redirect = False
        self.status = {
            "last_capture": None,
            "capture_error": None,
            "archive_error": None,
            "export": {"id": "", "state": "idle", "message": "", "count": 0},
        }
        self.settings = {
            "brightness": 0,
            "contrast": 0,
            "saturation": 0,
            "h_mirror": 0,
            "v_flip": 1,
            "resolution": 13,
        }
        self.writes = []
        self.exports = []
        self.requests = []
        self.invalid = None
        self.days = {"timezone": "America/Los_Angeles", "days": {"2026-06-12": 3}}

    async def async_start(self):
        @web.middleware
        async def auth(request, handler):
            self.requests.append((request.method, request.path))
            if request.headers.get("Authorization") != f"Bearer {TOKEN}":
                return web.json_response({"error": "Unauthorized."}, status=401)
            if self.offline:
                return web.json_response(
                    {"error": "The WittCam app is offline."}, status=503
                )
            return await handler(request)

        app = web.Application(middlewares=[auth])
        app.add_routes(
            [
                web.get("/v1/camera", self.get_camera),
                web.get("/v1/settings", self.get_settings),
                web.put("/v1/settings", self.put_setting),
                web.get("/v1/snapshot", self.snapshot),
                web.get("/v1/status", self.get_status),
                web.get("/v1/days", self.get_days),
                web.post("/v1/calendar-exports", self.submit),
                web.delete("/v1/exports/{id}", self.cancel),
            ]
        )
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        return f"127.0.0.1:{self.runner.addresses[0][1]}"

    async def get_camera(self, request):
        return web.json_response({"mac": MAC})

    async def get_settings(self, request):
        return web.json_response(self.settings)

    async def put_setting(self, request):
        change = await request.json()
        self.writes.append(change)
        if change["value"] == self.invalid:
            return web.json_response(
                {"error": "The camera rejected the setting."}, status=502
            )
        self.settings[change["field"]] = change["value"]
        return web.json_response(self.settings)

    async def snapshot(self, request):
        if self.redirect:
            raise web.HTTPTemporaryRedirect("/token-sink")
        return web.Response(body=JPEG, content_type="image/jpeg")

    async def get_status(self, request):
        return web.json_response(self.status)

    async def get_days(self, request):
        return web.json_response(self.days)

    async def submit(self, request):
        if self.status["export"]["state"] in ("queued", "running"):
            return web.json_response(
                {"error": "An export is already queued or running."}, status=409
            )
        fields = await request.json()
        if fields.get("end_date", fields["start_date"]) < fields["start_date"]:
            return web.json_response(
                {"error": "The end must be on or after the start."}, status=400
            )
        self.exports.append(fields)
        self.export_status("queued", "Export queued with the selected dates.")
        return web.json_response({"id": self.status["export"]["id"]}, status=202)

    async def cancel(self, request):
        export = self.status["export"]
        if export["id"] != request.match_info["id"] or export["state"] != "queued":
            return web.json_response({"error": "It already renders."}, status=409)
        self.export_status("idle", "Export cancelled.")
        self.status["export_phase"] = "cancelled"
        return web.Response(status=204)

    def export_status(self, state, message, count=0):
        self.status["export"] = {
            "id": str(len(self.exports)),
            "state": state,
            "message": message,
            "count": count,
        }


class RuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        shutil.copytree(
            REPO / "custom_components/wittcam", self.root / "custom_components/wittcam"
        )
        self.app = FakeWittcamApp()
        self.host = await self.app.async_start()
        self.addAsyncCleanup(self.app.runner.cleanup)

        # Use the tracked YAML and real HA !secret resolution. Change only the app address.
        source = (REPO / "configuration.yaml").read_text()
        block = re.search(r"(?m)^wittcam:\n(?:[ \t]+[^\n]*\n)+", source)
        self.assertIsNotNone(block, "tracked configuration must declare wittcam")
        config_file = self.root / "configuration.yaml"
        config_file.write_text(
            block.group().replace("894a6dc5-wittcam:8098", self.host)
        )
        (self.root / "secrets.yaml").write_text(f"wittcam_api_token: {TOKEN}\n")
        self.config = load_yaml(str(config_file), Secrets(str(self.root)))

        resolver = ThreadedResolver()
        self.addAsyncCleanup(resolver.close)
        resolver_patch = patch(
            "homeassistant.helpers.aiohttp_client._async_get_or_create_resolver",
            return_value=resolver,
        )
        resolver_patch.start()
        self.addCleanup(resolver_patch.stop)
        self.hass = None

    async def asyncTearDown(self):
        await self.stop_core()
        for name in tuple(sys.modules):
            if name == "custom_components" or name.startswith(
                "custom_components.wittcam"
            ):
                del sys.modules[name]

    async def start_core(self, *, configure_wittcam=True):
        self.hass = HomeAssistant(str(self.root))
        loader.async_setup(self.hass)

        config = self.config if configure_wittcam else {}
        result = await bootstrap.async_from_config_dict(config, self.hass)
        self.assertIsNotNone(result)
        await self.hass.async_start()
        await self.hass.async_block_till_done()

    async def stop_core(self):
        if self.hass:
            await self.hass.async_stop(force=True)
            self.hass = None

    @property
    def entry(self):
        (entry,) = self.hass.config_entries.async_entries("wittcam")
        return entry

    @property
    def entities(self):
        registry = entity_registry.async_get(self.hass)
        return {
            entry.entity_id: entry
            for entry in registry.entities.values()
            if entry.platform == "wittcam"
        }

    def notification(self, notification_id):
        notices = persistent_notification._async_get_or_create_notifications(self.hass)
        return notices.get(notification_id, {}).get("message", "")

    async def service(self, domain, service, **fields):
        return await self.hass.services.async_call(
            domain, service, fields, blocking=True
        )

    async def response_service(self, service, **fields):
        return await self.hass.services.async_call(
            "wittcam", service, fields, blocking=True, return_response=True
        )

    async def wait_for_entry(self, state):
        async with asyncio.timeout(20):
            while self.entry.state is not state:
                await asyncio.sleep(0.1)
        await self.hass.async_block_till_done()

    async def status_poll(self):
        await self.entry.runtime_data.status.async_refresh()

    async def test_import_and_keep_camera_and_image_controls(self):
        await self.start_core()
        self.assertEqual(self.entry.state, ConfigEntryState.LOADED)
        self.assertEqual(dict(self.entry.data), {})
        self.assertEqual(set(self.entities), ENTITY_IDS)
        (device_id,) = {row.device_id for row in self.entities.values()}
        device = device_registry.async_get(self.hass).async_get(device_id)
        self.assertIn(("wittcam", MAC), device.identifiers)
        self.assertEqual(self.entities["camera.wittcam"].unique_id, f"{MAC}_camera")
        self.assertNotIn(("GET", "/v1/snapshot"), self.app.requests)

        image = await camera.async_get_image(self.hass, "camera.wittcam")
        self.assertEqual(image.content, JPEG)

        await self.service(
            "number", "set_value", entity_id="number.wittcam_brightness", value=2
        )
        await self.service(
            "switch", "turn_off", entity_id="switch.wittcam_flip_vertically"
        )
        await self.service(
            "select",
            "select_option",
            entity_id="select.wittcam_resolution",
            option="VGA (640×480)",
        )
        self.assertEqual(
            self.app.writes,
            [
                {"field": "brightness", "value": 2},
                {"field": "v_flip", "value": 0},
                {"field": "resolution", "value": 8},
            ],
        )
        self.assertEqual(
            self.hass.states.get("select.wittcam_resolution").state, "VGA (640×480)"
        )
        self.assertEqual(
            self.hass.states.get("switch.wittcam_flip_vertically").state, "off"
        )

        self.app.invalid = 1
        with self.assertRaisesRegex(HomeAssistantError, "camera rejected"):
            await self.service(
                "number", "set_value", entity_id="number.wittcam_brightness", value=1
            )
        self.assertEqual(
            float(self.hass.states.get("number.wittcam_brightness").state), 2
        )

        self.app.redirect = True
        with self.assertRaises(HomeAssistantError):
            await camera.async_get_image(self.hass, "camera.wittcam")
        self.assertNotIn(("GET", "/token-sink"), self.app.requests)

        entry_id = self.entry.entry_id
        self.assertTrue(await self.hass.config_entries.async_unload(entry_id))
        self.assertFalse(self.hass.services.has_service("wittcam", "render_timelapse"))
        self.assertFalse(self.hass.services.has_service("wittcam", "cancel_timelapse"))
        self.assertFalse(self.hass.services.has_service("wittcam", "available_days"))
        self.assertTrue(await self.hass.config_entries.async_setup(entry_id))
        self.assertTrue(self.hass.services.has_service("wittcam", "render_timelapse"))

    async def test_services_track_running_complete_and_failed_exports(self):
        await self.start_core()
        self.assertEqual(await self.response_service("available_days"), self.app.days)
        result = await self.response_service(
            "render_timelapse",
            start_date="2026-06-12",
            end_date="2026-06-14",
            daily=True,
        )
        self.assertEqual(
            self.app.exports,
            [
                {
                    "start_date": "2026-06-12",
                    "end_date": "2026-06-14",
                    "daily": True,
                }
            ],
        )
        self.assertEqual(result, {"id": "1"})
        self.assertIn("Export queued", self.notification("wittcam_export"))
        with self.assertRaisesRegex(
            ServiceValidationError, "already queued or running"
        ):
            await self.service(
                "wittcam",
                "render_timelapse",
                start_date="2026-06-12",
                end_date="2026-06-12",
            )

        self.app.export_status("running", "Rendering the export.")
        await self.status_poll()
        self.assertEqual(self.notification("wittcam_export"), "Rendering the export.")
        attrs = self.hass.states.get("sensor.wittcam_last_capture").attributes
        self.assertEqual(
            (
                attrs["export_id"],
                attrs["export_state"],
                attrs["export_count"],
                attrs["export_message"],
            ),
            ("1", "running", 0, "Rendering the export."),
        )

        # Core can restart while the app continues working on the export.
        await self.stop_core()
        self.app.export_status(
            "complete", "Exported 3 photos to Custom → Latest.mp4.", 3
        )
        await self.start_core()
        self.assertIn("3 photos", self.notification("wittcam_export"))
        self.assertIn("WittCam%2FCustom", self.notification("wittcam_export"))

        # A result that was already announced stays quiet after the next restart.
        await self.stop_core()
        await self.start_core()
        self.assertEqual(self.notification("wittcam_export"), "")

        with self.assertRaisesRegex(ServiceValidationError, "end must be on or after"):
            await self.service(
                "wittcam",
                "render_timelapse",
                start_date="2026-06-14",
                end_date="2026-06-12",
            )
        await self.service(
            "wittcam",
            "render_timelapse",
            start_date="2026-06-14",
            end_date="2026-06-14",
        )
        self.assertFalse(self.app.exports[-1]["daily"])
        self.app.export_status(
            "failed", "Export failed. No daylight photos were found."
        )
        await self.status_poll()
        self.assertIn("No daylight photos", self.notification("wittcam_export"))
        await self.stop_core()
        await self.start_core()
        self.assertEqual(self.notification("wittcam_export"), "")

        for fields in (
            {"start_date": "2026-06-14"},
            {
                "start_date": "2026-06-14",
                "end_date": "2026-06-14",
                "start_time": "07:30",
            },
        ):
            with self.assertRaises(vol.Invalid):
                await self.service("wittcam", "render_timelapse", **fields)
        with self.assertRaises(vol.Invalid):
            await self.response_service("available_days", extra=True)
        for days in (
            {"2026-6-12": 1},
            {"2026-02-30": 1},
            {"2026-06-12": 0},
            {"2026-06-12": True},
        ):
            self.app.days["days"] = days
            with self.assertRaisesRegex(HomeAssistantError, "invalid available days"):
                await self.response_service("available_days")
        self.app.days["days"] = {"2026-06-12": 3, "2026-06-13": 2}
        self.app.days["recovered_days"] = ["2026-06-13"]
        self.assertEqual(await self.response_service("available_days"), self.app.days)
        for recovered in ("2026-06-13", ["2026-06-14"], ["2026-06-13"] * 2, [1]):
            self.app.days["recovered_days"] = recovered
            with self.assertRaisesRegex(HomeAssistantError, "invalid available days"):
                await self.response_service("available_days")
        del self.app.days["recovered_days"]
        self.app.days["days"] = {}
        self.assertEqual((await self.response_service("available_days"))["days"], {})

        self.assertFalse((self.root / ".storage/wittcam").exists())
        self.assertNotIn(("GET", "/v1/snapshot"), self.app.requests)

    async def test_waiting_cancelling_and_the_previous_video(self):
        def export_attributes():
            attributes = self.hass.states.get("sensor.wittcam_last_capture").attributes
            return [
                attributes[name]
                for name in ("export_state", "export_phase", "latest_export_id")
            ]

        await self.start_core()
        # WittCam 1.2.0 reports no phases.
        self.assertEqual(export_attributes(), ["idle", "idle", ""])
        self.app.export_status("complete", "Exported 3 photos.", 3)
        await self.status_poll()
        self.assertEqual(export_attributes(), ["complete", "complete", "0"])

        latest = {"id": "0", "message": "Exported 3 photos.", "count": 3}
        self.app.status.update(export_phase="waiting", latest_export=latest)
        dates = {"start_date": "2026-06-12", "end_date": "2026-06-12"}
        await self.service("wittcam", "render_timelapse", **dates)
        # The card sees the new export at once, without waiting for the next poll.
        self.assertEqual(export_attributes(), ["queued", "waiting", "0"])
        self.assertIn("Export queued", self.notification("wittcam_export"))

        with self.assertRaisesRegex(ServiceValidationError, "already renders"):
            await self.service("wittcam", "cancel_timelapse", id="7")
        for bad_id in ("", "../status", None):
            with self.assertRaises(vol.Invalid):
                await self.service("wittcam", "cancel_timelapse", id=bad_id)
        # A refused cancellation also shows the current state.
        self.app.status["export_phase"] = "queued"
        with self.assertRaisesRegex(ServiceValidationError, "already renders"):
            await self.service("wittcam", "cancel_timelapse", id="7")
        self.assertEqual(export_attributes(), ["queued", "queued", "0"])
        await self.service("wittcam", "cancel_timelapse", id="1")
        self.assertEqual(export_attributes(), ["idle", "cancelled", "0"])
        self.assertEqual(self.notification("wittcam_export"), "")

        for wrong in (
            {"export_phase": "paused"},
            {"export_phase": None},
            {"latest_export": "0"},
            {"latest_export": {}},
            {"latest_export": {"id": 1}},
        ):
            with self.subTest(wrong), patch.dict(self.app.status, wrong):
                await self.status_poll()
                self.assertFalse(self.entry.runtime_data.status.last_update_success)
        self.app.status["latest_export"] = None
        await self.status_poll()
        self.assertEqual(export_attributes(), ["idle", "cancelled", ""])

    async def test_status_reports_errors_and_recovers(self):
        await self.start_core()
        self.app.status.update(
            capture_error="Scheduled capture failed.",
            archive_error="Could not encode yesterday's video.",
        )
        await self.status_poll()
        self.assertEqual(
            self.notification("wittcam_timelapse"),
            "Scheduled capture failed.\nCould not encode yesterday's video.",
        )
        self.app.offline = True
        await self.status_poll()
        await self.entry.runtime_data.coordinator.async_refresh()
        self.assertEqual(self.hass.states.get("camera.wittcam").state, "unavailable")
        self.assertEqual(
            self.hass.states.get("sensor.wittcam_last_capture").state, "unavailable"
        )
        self.assertEqual(
            self.hass.states.get("number.wittcam_brightness").state, "unavailable"
        )

        self.app.offline = False
        self.app.status.update(
            capture_error=None,
            archive_error=None,
            last_capture="2026-06-12T12:00:00-07:00",
        )
        await self.status_poll()
        await self.entry.runtime_data.coordinator.async_refresh()
        self.assertEqual(
            self.hass.states.get("sensor.wittcam_last_capture").state,
            "2026-06-12T19:00:00+00:00",
        )
        self.assertEqual(self.hass.states.get("camera.wittcam").state, "idle")
        self.assertNotEqual(
            self.hass.states.get("number.wittcam_brightness").state, "unavailable"
        )
        self.assertEqual(self.notification("wittcam_timelapse"), "")

    async def test_upgrade_and_retry_keep_registry_links_when_app_starts_later(self):
        await self.start_core()
        registry = entity_registry.async_get(self.hass)
        registry.async_update_entity("camera.wittcam", new_entity_id="camera.garden")
        entry_id = self.entry.entry_id
        device_id = self.entities["camera.garden"].device_id
        await self.stop_core()

        # Restore the version-one entry's actual persisted fields as they were before upgrade.
        # An older installation has no last-capture sensor yet.
        entries_path = self.root / ".storage/core.config_entries"
        saved = json.loads(entries_path.read_text())
        (record,) = [
            entry for entry in saved["data"]["entries"] if entry["entry_id"] == entry_id
        ]
        legacy_host = "127.0.0.1:1"
        record.update(data={"host": legacy_host}, unique_id=legacy_host)
        entries_path.write_text(json.dumps(saved))
        entities_path = self.root / ".storage/core.entity_registry"
        saved_entities = json.loads(entities_path.read_text())
        saved_entities["data"]["entities"] = [
            row
            for row in saved_entities["data"]["entities"]
            if row["entity_id"] != "sensor.wittcam_last_capture"
        ]
        entities_path.write_text(json.dumps(saved_entities))

        self.app.offline = True
        await self.start_core()
        self.assertEqual(self.entry.entry_id, entry_id)
        await self.wait_for_entry(ConfigEntryState.SETUP_RETRY)
        self.assertEqual(dict(self.entry.data), {})
        self.assertEqual(self.hass.states.get("camera.garden").state, "unavailable")
        with self.assertRaisesRegex(HomeAssistantError, "app is offline"):
            await self.service(
                "wittcam",
                "render_timelapse",
                start_date="2026-06-12",
                end_date="2026-06-12",
            )

        self.app.offline = False
        await self.wait_for_entry(ConfigEntryState.LOADED)
        self.assertEqual(self.entities["camera.garden"].device_id, device_id)
        self.assertEqual(self.entities["camera.garden"].unique_id, f"{MAC}_camera")
        self.assertNotIn("camera.wittcam", self.entities)
        self.assertEqual(self.hass.states.get("camera.garden").state, "idle")
        self.assertIn("sensor.wittcam_last_capture", self.entities)
        self.assertNotIn(TOKEN, entries_path.read_text())

    async def test_legacy_entry_without_yaml_does_not_contact_camera(self):
        legacy_host = self.host
        entry = config_entries.ConfigEntry(
            data={"host": legacy_host},
            discovery_keys=MappingProxyType({}),
            domain="wittcam",
            minor_version=1,
            options={},
            pref_disable_new_entities=False,
            pref_disable_polling=False,
            source="import",
            subentries_data=[],
            title="WittCam",
            unique_id=legacy_host,
            version=1,
        )
        entries_path = self.root / ".storage" / config_entries.STORAGE_KEY
        entries_path.parent.mkdir()
        entries_path.write_bytes(
            orjson.dumps(
                {
                    "version": config_entries.STORAGE_VERSION,
                    "minor_version": config_entries.STORAGE_VERSION_MINOR,
                    "key": config_entries.STORAGE_KEY,
                    "data": {"entries": [entry.as_storage_fragment]},
                }
            )
        )

        await self.start_core(configure_wittcam=False)
        await self.wait_for_entry(ConfigEntryState.SETUP_ERROR)
        self.assertEqual(self.app.requests, [])
        self.assertFalse(self.hass.services.has_service("wittcam", "render_timelapse"))


if __name__ == "__main__":
    unittest.main()
