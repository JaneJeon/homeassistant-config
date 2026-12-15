"""Exercise the YAML-imported integration in an official Home Assistant image."""

import asyncio
from datetime import UTC, date, datetime, time, timedelta
from io import BytesIO
from pathlib import Path
import re
import shutil
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from PIL import Image
from aiohttp import web
from aiohttp.resolver import ThreadedResolver
from homeassistant import bootstrap, loader
from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry, entity_registry, event
from homeassistant.util import dt as dt_util
import yaml

REPO = Path("/repo")
with BytesIO() as image:
    Image.new("RGB", (16, 16), color="green").save(image, format="JPEG")
    JPEG = image.getvalue()


class RuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "custom_components").mkdir()
        shutil.copytree(
            REPO / "custom_components/wittcam", self.root / "custom_components/wittcam"
        )
        self.values = {
            "brightness": "0",
            "contrast": "0",
            "saturation": "0",
            "h_mirror": "0",
            "v_flip": "1",
            "resolution": "13",
        }
        self.setting_writes = []
        self.captures = 0
        self.offline = False
        app = web.Application()

        async def mac(request):
            return web.json_response({"sta_mac": "aa:bb:cc:dd:ee:ff"})

        async def settings(request):
            return web.json_response(self.values)

        async def update(request):
            changes = await request.json()
            self.setting_writes.append(changes)
            self.values.update(changes)
            return web.Response()

        async def capture(request):
            self.captures += 1
            await asyncio.sleep(0.05)
            if self.offline:
                raise web.HTTPServiceUnavailable()
            return web.Response(body=JPEG, content_type="image/jpeg")

        app.add_routes(
            [
                web.get("/get_ws_settings", mac),
                web.get("/get_video_info", settings),
                web.post("/set_video_info", update),
                web.get("/capture", capture),
            ]
        )
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        # Preserve the tracked YAML integration shape while replacing its real host.
        source = (REPO / "configuration.yaml").read_text()
        block = re.search(r"(?m)^wittcam:\n(?:[ \t]+[^\n]*\n)+", source)
        self.assertIsNotNone(block, "tracked configuration must declare wittcam")
        config = yaml.safe_load(block.group())["wittcam"]
        config["host"] = f"127.0.0.1:{port}"
        self.local_zone = ZoneInfo("America/Los_Angeles")
        self.now = datetime(
            dt_util.utcnow().year + 1, 6, 15, 12, 1, tzinfo=self.local_zone
        )
        self.previous_timezone = dt_util.get_default_time_zone()
        self.addCleanup(dt_util.set_default_time_zone, self.previous_timezone)
        for patcher in (
            patch.object(dt_util, "utcnow", side_effect=lambda: self.now.astimezone(UTC)),
            patch.object(
                dt_util,
                "now",
                side_effect=lambda tz=None: self.now.astimezone(tz) if tz else self.now,
            ),
            patch.object(event, "time_tracker_utcnow", side_effect=lambda: self.now.astimezone(UTC)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.schedules = []
        original_track = event.async_track_time_change

        def track(hass, action, **kwargs):
            registration = {"active": True, "options": kwargs}
            registration["clock"] = self.clock_for(registration)
            with patch.object(event, "async_track_point_in_utc_time", registration["clock"]):
                unsubscribe = original_track(hass, action, **kwargs)
            self.schedules.append(registration)

            def cancel():
                registration["active"] = False
                unsubscribe()

            return cancel

        self.resolver = ThreadedResolver()
        self.resolver_patch = patch(
            "homeassistant.helpers.aiohttp_client._async_get_or_create_resolver",
            return_value=self.resolver,
        )
        self.resolver_patch.start()
        self.hass = HomeAssistant(str(self.root))
        loader.async_setup(self.hass)
        integration = await loader.async_get_integration(self.hass, "wittcam")
        await integration.async_get_component()
        self.timelapse = sys.modules["custom_components.wittcam.timelapse"]
        self.archive = sys.modules["custom_components.wittcam.archive"]
        self.track_patch = patch.object(
            self.timelapse, "async_track_time_change", side_effect=track
        )
        self.track_patch.start()

        result = await bootstrap.async_from_config_dict(
            {
                "homeassistant": {
                    "latitude": 37.75,
                    "longitude": -122.4,
                    "elevation": 10,
                    "time_zone": "America/Los_Angeles",
                },
                "sun": {},
                "wittcam": config,
            },
            self.hass,
        )
        self.assertIsNotNone(result)
        await self.hass.async_start()
        await self.settle()

    def clock_for(self, registration):
        def schedule_timer(hass, job, when):
            timer = {"hass": hass, "job": job, "when": when, "active": True}
            registration["timer"] = timer

            def cancel():
                timer["active"] = False

            return cancel

        return schedule_timer

    def refresh_sun(self):
        sun = self.hass.config_entries.async_entries("sun")[0].runtime_data
        sun.update_location(initial=True)

    def fire_tick(self, when=None, *, refresh_sun=True):
        registration = self.schedules[-1]
        timer = registration["timer"]
        self.assertTrue(timer["active"])
        self.now = dt_util.as_local(when or timer["when"])
        if refresh_sun:
            self.refresh_sun()
        # Drive the timer registered by HA's actual time-pattern matcher.
        timer["active"] = False
        with patch.object(event, "async_track_point_in_utc_time", registration["clock"]):
            self.hass.async_run_hass_job(timer["job"], self.now.astimezone(UTC))

    @property
    def notification(self):
        entry = persistent_notification._async_get_or_create_notifications(self.hass).get(
            "wittcam_timelapse"
        )
        return entry["message"] if entry else ""

    @property
    def export_notification(self):
        entry = persistent_notification._async_get_or_create_notifications(self.hass).get(
            "wittcam_export"
        )
        return entry["message"] if entry else ""

    async def render(self, **data):
        await self.hass.services.async_call("wittcam", "render_timelapse", data, blocking=True)

    @property
    def originals(self):
        return sorted((self.root / ".storage/wittcam/originals").glob("*/*.jpg"))

    @property
    def entry(self):
        return self.hass.config_entries.async_entries("wittcam")[0]

    @property
    def client(self):
        return self.hass.data["wittcam"][self.entry.entry_id].client

    async def settle(self):
        await asyncio.sleep(0.4)
        await self.hass.async_block_till_done()

    async def asyncTearDown(self):
        if hasattr(self, "hass"):
            await self.hass.async_stop(force=True)
        if hasattr(self, "runner"):
            await self.runner.cleanup()
        if hasattr(self, "track_patch"):
            self.track_patch.stop()
        if hasattr(self, "resolver_patch"):
            self.resolver_patch.stop()
        if hasattr(self, "resolver"):
            await self.resolver.close()
        # The loader mounts this namespace once per interpreter. The next test
        # needs it to point to its own temporary Home Assistant config directory.
        for name in tuple(sys.modules):
            if name == "custom_components" or name.startswith("custom_components.wittcam"):
                del sys.modules[name]
        self.tmp.cleanup()

    async def test_import_entities_settings_and_capture(self):
        entries = self.hass.config_entries.async_entries("wittcam")
        self.assertEqual(len(entries), 1)

        entities = entity_registry.async_get(self.hass)
        rows = [e for e in entities.entities.values() if e.platform == "wittcam"]
        self.assertEqual(
            {e.entity_id for e in rows},
            {
                "camera.wittcam",
                "number.wittcam_brightness",
                "number.wittcam_contrast",
                "number.wittcam_saturation",
                "select.wittcam_resolution",
                "switch.wittcam_flip_vertically",
                "switch.wittcam_mirror_horizontally",
            },
        )
        self.assertEqual(len({e.device_id for e in rows}), 1)
        device = device_registry.async_get(self.hass).async_get(rows[0].device_id)
        self.assertIn(("wittcam", "aa:bb:cc:dd:ee:ff"), device.identifiers)
        client = self.hass.data["wittcam"][entries[0].entry_id].client
        self.assertEqual(self.captures, 1)  # Startup capture, without viewers.
        client._frame_time = 0
        self.assertEqual(
            await asyncio.gather(*(client.async_snapshot() for _ in range(8))),
            [JPEG] * 8,
        )
        self.assertEqual(self.captures, 2)
        self.assertEqual(len(self.schedules), 1)
        self.assertEqual(self.schedules[0]["options"], {"minute": "/5", "second": 0})
        self.assertTrue(self.schedules[0]["active"])
        camera = next(e.entity_id for e in rows if e.domain == "camera")

        # A scheduled tick works without a viewer and reports an outage.
        self.assertEqual(
            dt_util.as_local(self.schedules[0]["timer"]["when"]).replace(microsecond=0),
            self.now.replace(minute=5, second=0),
        )
        client._frame_time = 0
        self.offline = True
        self.fire_tick()
        await self.settle()
        self.assertEqual(self.captures, 3)
        self.assertEqual(self.hass.states.get(camera).state, "unavailable")
        self.assertIn("Capture:", self.notification)

        self.offline = False
        self.fire_tick()
        await self.settle()
        self.assertEqual(self.captures, 4)
        self.assertNotEqual(self.hass.states.get(camera).state, "unavailable")
        self.assertEqual(self.notification, "")
        self.assertEqual(len(self.originals), 2)

        client._frame_time = 0
        with patch.object(self.archive, "MIN_FREE_BYTES", 2**100):
            self.fire_tick()
            await self.settle()
            self.assertIn("Capture:", self.notification)
        client._frame_time = 0
        self.fire_tick()
        await self.settle()
        self.assertEqual(self.notification, "")

        self.assertTrue(
            await self.hass.config_entries.async_unload(entries[0].entry_id)
        )
        self.assertFalse(self.schedules[0]["active"])
        self.assertTrue(await self.hass.config_entries.async_setup(entries[0].entry_id))
        await self.settle()
        self.assertEqual(len(self.schedules), 2)
        self.assertEqual(sum(x["active"] for x in self.schedules), 1)
        self.assertEqual(self.captures, 7)

    async def test_sun_gate_and_local_rollover(self):
        self.assertEqual(self.hass.states.get("sun.sun").state, "above_horizon")
        rising, setting = self.timelapse._daylight(self.hass, self.now.date())
        self.assertEqual(rising.date(), self.now.date())
        self.assertEqual(setting.date(), self.now.date())
        self.assertEqual(setting.astimezone(UTC).date(), self.now.date() + timedelta(days=1))

        self.client._frame_time = 0
        # This California afternoon belongs to the following UTC day.
        self.fire_tick(self.now.replace(hour=17, minute=15))
        await self.settle()
        self.assertEqual(self.captures, 2)
        self.assertEqual({path.parent.name for path in self.originals}, {self.now.date().isoformat()})

        for state in (None, "unknown", "unavailable"):
            with self.subTest(state=state):
                if state is None:
                    self.hass.states.async_remove("sun.sun")
                else:
                    self.hass.states.async_set("sun.sun", state)
                self.client._frame_time = 0
                self.fire_tick(refresh_sun=False)
                await self.settle()
                self.assertEqual(self.captures, 2)
                self.assertIn(f"sun.sun is {state or 'missing'}", self.notification)

        with patch.object(self.archive.Archive, "maintain", autospec=True) as maintain:
            tomorrow = self.now.replace(hour=0, minute=0) + timedelta(days=1)
            self.fire_tick(tomorrow)
            await self.settle()
            self.assertEqual(self.hass.states.get("sun.sun").state, "below_horizon")
            self.assertEqual(self.captures, 2)
            self.assertEqual(self.notification, "")
            self.assertEqual(maintain.call_args.args[1].date(), tomorrow.date())
            self.fire_tick()
            await self.settle()
            self.assertEqual(maintain.call_count, 1)

        # Viewing the camera still works at night.
        self.assertEqual(await self.client.async_snapshot(), JPEG)
        self.assertEqual(self.captures, 3)

    async def test_slow_maintenance_allows_capture_and_unload_waits(self):
        entry_id = self.entry.entry_id
        self.assertTrue(await self.hass.config_entries.async_unload(entry_id))
        started = asyncio.Event()
        release = Event()

        def slow_maintenance(archive, now):
            self.hass.loop.call_soon_threadsafe(started.set)
            if not release.wait(8):
                raise RuntimeError("test did not release maintenance")

        with (
            patch.object(
                self.archive.Archive, "maintain", autospec=True, side_effect=slow_maintenance
            ) as maintain,
            patch.object(self.archive.Archive, "render_range", autospec=True) as render,
        ):
            unload = None
            try:
                self.assertTrue(await self.hass.config_entries.async_setup(entry_id))
                await asyncio.wait_for(started.wait(), 3)
                await self.render(start_date=self.now.date())
                await self.settle()
                self.assertIn("Export queued", self.export_notification)
                for capture_count in (3, 4):
                    self.client._frame_time = 0
                    self.fire_tick()
                    await self.settle()
                    self.assertEqual(self.captures, capture_count)
                self.assertEqual(len(self.originals), 3)
                self.assertEqual(maintain.call_count, 1)
                render.assert_not_called()

                unload = asyncio.create_task(self.hass.config_entries.async_unload(entry_id))
                await self.settle()
                self.assertFalse(self.schedules[-1]["active"])
                self.assertFalse(unload.done())
            finally:
                release.set()
                if unload is not None:
                    self.assertTrue(await asyncio.wait_for(unload, 3))

        render.assert_not_called()
        self.assertIn("Export cancelled because WittCam unloaded", self.export_notification)

    async def test_archive_retry_and_independent_capture_errors(self):
        entry_id = self.entry.entry_id
        self.assertTrue(await self.hass.config_entries.async_unload(entry_id))
        with patch.object(self.archive.Archive, "maintain", autospec=True) as maintain:
            maintain.side_effect = [self.archive.ArchiveError("encode timed out"), None]
            self.assertTrue(await self.hass.config_entries.async_setup(entry_id))
            started_at = self.now
            await self.settle()
            self.assertIn("Archive: encode timed out", self.notification)
            self.assertEqual(self.captures, 2)

            self.client._frame_time = 0
            self.offline = True
            self.fire_tick(started_at.replace(minute=5))
            await self.settle()
            self.assertEqual(maintain.call_count, 1)
            self.assertIn("Archive: encode timed out", self.notification)
            self.assertIn("Capture:", self.notification)

            self.fire_tick(started_at + timedelta(hours=1, minutes=4))
            await self.settle()
            self.assertEqual(maintain.call_count, 2)
            self.assertIn("Capture:", self.notification)
            self.assertNotIn("Archive:", self.notification)

            self.offline = False
            self.fire_tick()
            await self.settle()
            self.assertEqual(self.notification, "")

    async def test_archive_initialization_retries_after_failure(self):
        entry_id = self.entry.entry_id
        self.assertTrue(await self.hass.config_entries.async_unload(entry_id))
        with patch.object(self.timelapse, "Archive") as prepare:
            prepare.side_effect = [OSError("disk unavailable"), prepare.return_value]
            self.assertTrue(await self.hass.config_entries.async_setup(entry_id))
            await self.settle()
            self.assertIn("Archive initialization: disk unavailable", self.notification)
            self.fire_tick()
            await self.settle()
            self.assertEqual(prepare.call_count, 1)
            self.assertEqual(self.captures, 1)

            self.client._frame_time = 0
            self.fire_tick(self.now + timedelta(hours=1))
            await self.settle()
            self.assertEqual(prepare.call_count, 2)
            self.assertEqual(self.captures, 2)
            self.assertEqual(self.notification, "")

    async def test_failed_legacy_migration_does_not_block_capture(self):
        entry_id = self.entry.entry_id
        self.assertTrue(await self.hass.config_entries.async_unload(entry_id))
        with (
            patch.object(self.archive.Archive, "migrate_legacy", side_effect=OSError("legacy folder inaccessible")),
            patch.object(self.archive.Archive, "maintain", autospec=True) as maintain,
        ):
            self.assertTrue(await self.hass.config_entries.async_setup(entry_id))
            await self.settle()
            self.assertEqual(self.captures, 2)
            self.assertIn("Archive: legacy folder inaccessible", self.notification)

            self.client._frame_time = 0
            self.fire_tick()
            await self.settle()
            self.assertEqual(self.captures, 3)
            self.assertEqual(len(self.originals), 2)
            self.assertIn("Archive: legacy folder inaccessible", self.notification)

            tomorrow = self.now.replace(hour=0, minute=0) + timedelta(days=1)
            self.fire_tick(tomorrow)
            await self.settle()
            self.assertEqual(maintain.call_count, 2)
            self.assertEqual(self.captures, 3)
            self.assertEqual(self.notification, "")

    async def test_render_action_uses_ha_local_time_and_reports_counts(self):
        yesterday = self.now.date() - timedelta(days=1)
        with patch.object(self.archive.Archive, "render_range", autospec=True, return_value=1) as render:
            # Earlier clock time on the next date is valid for daily and continuous playback.
            await self.render(
                start_date=yesterday.isoformat(),
                end_date=self.now.date().isoformat(),
                start_time="15:00:00",
                end_time="10:30:00",
                daily=True,
            )
            await self.settle()
            _, start, end = render.call_args.args
            self.assertEqual(start, datetime.combine(yesterday, time(15), self.local_zone))
            self.assertEqual(end, datetime.combine(self.now.date(), time(10, 30), self.local_zone))
            self.assertEqual(start.astimezone(UTC).hour, 22)
            self.assertEqual(render.call_args.kwargs, {"daily": True})
            self.assertIn("Exported 1 photo to Custom", self.export_notification)
            self.assertIn("Skipped 1 date", self.export_notification)
            self.assertIn("15:00:00 through", self.export_notification)
            self.assertIn(
                "[Open Custom videos](/media-browser/browser/", self.export_notification
            )
            self.assertIn("%2FCustom)", self.export_notification)

            await self.render(start_date=self.now.date())
            await self.settle()
            _, start, end = render.call_args.args
            self.assertEqual(start, datetime.combine(self.now.date(), time.min, self.local_zone))
            self.assertEqual(end, datetime.combine(self.now.date(), time.max, self.local_zone))
            self.assertEqual(render.call_args.kwargs, {"daily": False})
            self.assertNotIn("Skipped", self.export_notification)

            november_1 = date(self.now.year - 1, 11, 1)
            fall_back = november_1 + timedelta(days=(6 - november_1.weekday()) % 7)
            await self.render(start_date=fall_back, start_time="01:15:00", end_time="01:30:00")
            await self.settle()
            _, start, end = render.call_args.args
            self.assertEqual(start.astimezone(UTC).time(), time(8, 15))
            self.assertEqual(end.astimezone(UTC).time(), time(9, 30))

    async def test_render_action_rejects_bad_ranges_and_reports_failures(self):
        today = self.now.date()
        oldest = today - timedelta(days=365)
        march_8 = date(today.year, 3, 8)
        spring_forward = march_8 + timedelta(days=(6 - march_8.weekday()) % 7)
        with patch.object(self.archive.Archive, "render_range", autospec=True) as render:
            for data in (
                {},
                {"start_date": "2026-13-01"},
                {"start_date": datetime.combine(today, time(12))},
                {"start_date": today, "start_time": "09:00:00+09:00"},
                {"start_date": today, "start_time": "09:00:00:09"},
                {"start_date": today, "daily": "sometimes"},
                {"start_date": today, "start_time": "15:00:00", "end_time": "08:00:00"},
                {"start_date": today, "end_date": oldest},
                {"start_date": today, "end_date": today + timedelta(days=1)},
                {"start_date": oldest - timedelta(days=1), "end_date": today},
                {"start_date": oldest - timedelta(days=1), "end_date": oldest},
                {"start_date": spring_forward, "start_time": "02:30:00"},
            ):
                with self.subTest(data=data), self.assertRaises(ServiceValidationError):
                    await self.render(**data)
            render.assert_not_called()

            render.side_effect = [
                1,
                self.archive.ArchiveError("No daylight photos were found in this range."),
                OSError("FFmpeg could not write the video"),
            ]
            await self.render(start_date=today)
            await self.settle()
            self.assertIn("Exported 1 photo", self.export_notification)
            for expected in ("No daylight photos", "FFmpeg could not write"):
                await self.render(start_date=today)
                await self.settle()
                self.assertIn("Export failed", self.export_notification)
                self.assertIn(expected, self.export_notification)
                self.assertNotIn("Open Custom videos", self.export_notification)

    async def test_slow_export_allows_capture_rejects_overlap_and_unloads(self):
        started = asyncio.Event()
        release = Event()
        cancel_requested = Event()

        def slow_render(archive, start, end, *, daily):
            self.hass.loop.call_soon_threadsafe(started.set)
            if not release.wait(8):
                raise RuntimeError("test did not release export")
            if cancel_requested.is_set():
                raise self.archive.ArchiveError("encode stopped")
            return 1

        entry_id = self.entry.entry_id
        with (
            patch.object(
                self.archive.Archive, "render_range", autospec=True, side_effect=slow_render
            ) as render,
            patch.object(
                self.archive.Archive,
                "stop_encoding",
                autospec=True,
                side_effect=lambda archive: cancel_requested.set(),
            ),
        ):
            unload = None
            try:
                await self.render(start_date=self.now.date())
                await asyncio.wait_for(started.wait(), 3)
                self.assertIn("Rendering the export", self.export_notification)

                with self.assertRaisesRegex(ServiceValidationError, "already queued or running"):
                    await self.render(start_date=self.now.date())
                self.assertIn("Rendering the export", self.export_notification)
                self.assertEqual(render.call_count, 1)

                self.client._frame_time = 0
                self.fire_tick()
                await self.settle()
                self.assertEqual(self.captures, 2)
                self.assertEqual(len(self.originals), 2)
                self.assertIn("Rendering the export", self.export_notification)

                unload = asyncio.create_task(self.hass.config_entries.async_unload(entry_id))
                await self.settle()
                self.assertFalse(self.hass.services.has_service("wittcam", "render_timelapse"))
                self.assertTrue(cancel_requested.is_set())
                self.assertFalse(unload.done())
            finally:
                release.set()
                if unload is not None:
                    self.assertTrue(await asyncio.wait_for(unload, 3))

        self.assertIn("Export cancelled because WittCam unloaded", self.export_notification)
        self.assertNotIn("Open Custom videos", self.export_notification)
        self.assertTrue(await self.hass.config_entries.async_setup(entry_id))
        self.assertTrue(self.hass.services.has_service("wittcam", "render_timelapse"))
        await self.settle()

    async def test_camera_setting_services_only_write_the_selected_field(self):
        for field in ("brightness", "contrast", "saturation"):
            state = self.hass.states.get(f"number.wittcam_{field}")
            self.assertEqual(state.attributes["mode"], "box")

        mirror = "switch.wittcam_mirror_horizontally"
        flip = "switch.wittcam_flip_vertically"
        resolution = "select.wittcam_resolution"
        self.assertEqual(self.hass.states.get(mirror).state, "off")
        self.assertEqual(self.hass.states.get(flip).state, "on")
        self.assertEqual(self.hass.states.get(resolution).state, "UXGA (1600×1200)")

        operations = [
            (mirror, "turn_on", {}, {"h_mirror": "1"}, "on"),
            (flip, "turn_off", {}, {"v_flip": "0"}, "off"),
            (mirror, "turn_off", {}, {"h_mirror": "0"}, "off"),
            (flip, "turn_on", {}, {"v_flip": "1"}, "on"),
            (
                resolution,
                "select_option",
                {"option": "VGA (640×480)"},
                {"resolution": "8"},
                "VGA (640×480)",
            ),
            (
                "number.wittcam_brightness",
                "set_value",
                {"value": 2},
                {"brightness": "2"},
                "2",
            ),
        ]
        for entity_id, service, data, change, expected_state in operations:
            with self.subTest(entity_id=entity_id, service=service):
                initial = self.values.copy()
                write_count = len(self.setting_writes)
                await self.hass.services.async_call(
                    entity_id.split(".", 1)[0],
                    service,
                    {"entity_id": entity_id, **data},
                    blocking=True,
                )
                self.assertEqual(self.values, initial | change)
                self.assertEqual(self.setting_writes[write_count:], [change])
                self.assertEqual(self.hass.states.get(entity_id).state, expected_state)

    async def test_unsupported_fields_have_independent_availability(self):
        entry = self.hass.config_entries.async_entries("wittcam")[0]
        settings = self.hass.data["wittcam"][entry.entry_id].coordinator
        mirror = "switch.wittcam_mirror_horizontally"
        flip = "switch.wittcam_flip_vertically"
        resolution = "select.wittcam_resolution"
        registry = entity_registry.async_get(self.hass)
        wittcam_ids = [
            entity.entity_id
            for entity in registry.entities.values()
            if entity.platform == "wittcam"
        ]
        for field, value, entity, old_state in (
            ("h_mirror", None, mirror, "off"),
            ("v_flip", "9", flip, "on"),
            ("resolution", "99", resolution, "UXGA (1600×1200)"),
        ):
            with self.subTest(field=field):
                previous = self.values.pop(field)
                if value is not None:
                    self.values[field] = value
                await settings.async_refresh()
                self.assertEqual(
                    {
                        entity_id
                        for entity_id in wittcam_ids
                        if self.hass.states.get(entity_id).state == "unavailable"
                    },
                    {entity},
                )
                self.values[field] = previous
                await settings.async_refresh()
                self.assertEqual(self.hass.states.get(entity).state, old_state)


if __name__ == "__main__":
    unittest.main(verbosity=2)
