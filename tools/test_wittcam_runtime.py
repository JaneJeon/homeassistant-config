"""Exercise the YAML-imported integration in an official Home Assistant image."""

import asyncio
from datetime import timedelta
from io import BytesIO

from pathlib import Path
import shutil
import re
import yaml
import tempfile
import sys
import unittest

from PIL import Image
from aiohttp import web
from aiohttp.resolver import ThreadedResolver
from unittest.mock import patch
from homeassistant import bootstrap, loader
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry, entity_registry, event
from homeassistant.util import dt as dt_util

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
        self.values = dict(brightness=0, contrast=0, saturation=0)
        self.captures = 0
        self.offline = False
        app = web.Application()

        async def mac(request):
            return web.json_response({"sta_mac": "aa:bb:cc:dd:ee:ff"})

        async def settings(request):
            return web.json_response(self.values)

        async def update(request):
            self.values.update({k: int(v) for k, v in (await request.json()).items()})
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
        self.schedules = []
        original_track = event.async_track_time_change

        def track(hass, action, **kwargs):
            unsubscribe = original_track(hass, action, **kwargs)
            if action.__module__.endswith("wittcam.timelapse"):
                registration = {"action": action, "active": True, "options": kwargs}
                self.schedules.append(registration)

                def cancel():
                    registration["active"] = False
                    unsubscribe()

                return cancel
            return unsubscribe

        self.track_patch = patch.object(
            event, "async_track_time_change", side_effect=track
        )
        self.track_patch.start()
        self.resolver = ThreadedResolver()
        self.resolver_patch = patch(
            "homeassistant.helpers.aiohttp_client._async_get_or_create_resolver",
            return_value=self.resolver,
        )
        self.resolver_patch.start()
        self.hass = HomeAssistant(str(self.root))
        loader.async_setup(self.hass)

        result = await bootstrap.async_from_config_dict(
            {"homeassistant": {}, "wittcam": config}, self.hass
        )
        self.assertIsNotNone(result)
        await self.hass.async_start()
        await self.settle()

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
        self.tmp.cleanup()

    async def test_import_entities_settings_and_capture(self):
        entries = self.hass.config_entries.async_entries("wittcam")
        self.assertEqual(len(entries), 1)

        entities = entity_registry.async_get(self.hass)
        rows = [e for e in entities.entities.values() if e.platform == "wittcam"]
        self.assertEqual(len(rows), 4)
        self.assertEqual(len({e.device_id for e in rows}), 1)
        device = device_registry.async_get(self.hass).async_get(rows[0].device_id)
        self.assertIn(("wittcam", "aa:bb:cc:dd:ee:ff"), device.identifiers)
        number = next(e.entity_id for e in rows if e.unique_id.endswith("_brightness"))
        await self.hass.services.async_call(
            "number", "set_value", {"entity_id": number, "value": 2}, blocking=True
        )
        self.assertEqual(self.values["brightness"], 2)
        self.assertEqual(self.hass.states.get(number).state, "2")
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

        # Keep simulated ticks on the same local date, including around midnight.
        now = dt_util.as_local(dt_util.now())
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        slot = (now.hour * 60 + now.minute) // 5

        def tick_time(offset):
            return midnight + timedelta(minutes=((slot + offset) % 288) * 5)

        # A scheduled tick works without a viewer and reports an outage.
        client._frame_time = 0
        self.offline = True
        self.schedules[0]["action"](tick_time(1))
        await self.settle()
        self.assertEqual(self.captures, 3)
        self.assertEqual(self.hass.states.get(camera).state, "unavailable")
        from homeassistant.components import persistent_notification

        self.assertIn(
            "wittcam_timelapse",
            persistent_notification._async_get_or_create_notifications(self.hass),
        )

        self.offline = False
        self.schedules[0]["action"](tick_time(2))
        await self.settle()
        self.assertEqual(self.captures, 4)
        self.assertNotEqual(self.hass.states.get(camera).state, "unavailable")
        self.assertNotIn(
            "wittcam_timelapse",
            persistent_notification._async_get_or_create_notifications(self.hass),
        )
        frames = list((self.root / ".storage/wittcam/frames").glob("*/*.jpg"))
        self.assertGreaterEqual(len(frames), 2)

        archive = sys.modules["custom_components.wittcam.archive"]
        client._frame_time = 0
        with patch.object(archive, "MAX_PENDING_BYTES", 0):
            self.schedules[0]["action"](tick_time(3))
            await self.settle()
            self.assertIn(
                "wittcam_timelapse",
                persistent_notification._async_get_or_create_notifications(self.hass),
            )
        client._frame_time = 0
        self.schedules[0]["action"](tick_time(4))
        await self.settle()
        self.assertNotIn(
            "wittcam_timelapse",
            persistent_notification._async_get_or_create_notifications(self.hass),
        )

        self.assertTrue(
            await self.hass.config_entries.async_unload(entries[0].entry_id)
        )
        self.assertFalse(self.schedules[0]["active"])
        self.assertTrue(await self.hass.config_entries.async_setup(entries[0].entry_id))
        await self.settle()
        self.assertEqual(len(self.schedules), 2)
        self.assertEqual(sum(x["active"] for x in self.schedules), 1)
        self.assertEqual(self.captures, 7)


if __name__ == "__main__":
    unittest.main(verbosity=2)
