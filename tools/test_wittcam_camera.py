"""Tests for the HP10 client without a camera or Home Assistant runtime."""

import asyncio
import importlib.util
from pathlib import Path
import unittest


spec = importlib.util.spec_from_file_location(
    "wittcam_client",
    Path(__file__).resolve().parents[1] / "custom_components/wittcam/client.py",
)
client_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(client_module)


class FakeClient(client_module.WittcamClient):
    def __init__(self):
        super().__init__(None, "camera")
        self.settings = {
            "brightness": "0",
            "contrast": "0",
            "saturation": "0",
            "h_mirror": "0",
            "v_flip": "1",
            "resolution": "13",
        }
        self.calls = []
        self.fail_capture = False
        self.lost_ack = False

    async def _request(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs.get("json")))
        await asyncio.sleep(0.01)
        if path == "/capture":
            if self.fail_capture:
                raise client_module.CameraError("offline")
            return b"frame"
        if path == "/set_video_info":
            self.settings.update(kwargs["json"])
            if self.lost_ack:
                raise client_module.CameraError("lost acknowledgement")
        return dict(self.settings)


class CameraClientTest(unittest.IsolatedAsyncioTestCase):
    def test_rejects_invalid_contents_with_jpeg_markers(self):
        with self.assertRaises(client_module.CameraError):
            client_module._check_jpeg(b"\xff\xd8bad image\xff\xd9")

    async def test_capture_sharing_cache_and_recovery(self):
        client = FakeClient()
        states = []
        client.listen(states.append)
        self.assertEqual(
            await asyncio.gather(*(client.async_snapshot() for _ in range(8))),
            [b"frame"] * 8,
        )
        self.assertEqual(len(client.calls), 1)
        await client.async_snapshot()
        self.assertEqual(len(client.calls), 1)
        client._frame_time = 0
        client.fail_capture = True
        with self.assertRaises(client_module.CameraError):
            await client.async_snapshot()
        client.fail_capture = False
        self.assertEqual(await client.async_snapshot(), b"frame")
        self.assertEqual(states, [True, False, True])

    async def test_serialized_single_field_writes_and_lost_ack(self):
        client = FakeClient()
        client.lost_ack = True
        await asyncio.gather(
            client.async_set("brightness", 2),
            client.async_set("contrast", -1),
            client.async_set("h_mirror", 1),
            client.async_set("v_flip", 0),
            client.async_set("resolution", 10),
        )
        self.assertEqual(
            client.settings,
            {
                "brightness": "2",
                "contrast": "-1",
                "saturation": "0",
                "h_mirror": "1",
                "v_flip": "0",
                "resolution": "10",
            },
        )
        self.assertEqual(
            [call[2] for call in client.calls if call[0] == "POST"],
            [
                {"brightness": "2"},
                {"contrast": "-1"},
                {"h_mirror": "1"},
                {"v_flip": "0"},
                {"resolution": "10"},
            ],
        )
        self.assertEqual(
            [call[0] for call in client.calls], ["POST", "GET"] * 5
        )

    async def test_poll_waits_for_write_and_readback(self):
        client = FakeClient()
        _, observed = await asyncio.gather(
            client.async_set("h_mirror", 1), client.async_settings()
        )
        self.assertEqual(observed["h_mirror"], 1)
        self.assertEqual([call[0] for call in client.calls], ["POST", "GET", "GET"])

    async def test_invalid_new_settings_preserve_supported_fields(self):
        client = FakeClient()
        client.settings.pop("h_mirror")
        client.settings["v_flip"] = True
        client.settings["resolution"] = "99"
        self.assertEqual(
            await client.async_settings(),
            {"brightness": 0, "contrast": 0, "saturation": 0},
        )
        actual = await client.async_set("saturation", -2)
        self.assertEqual(actual, {"brightness": 0, "contrast": 0, "saturation": -2})
        self.assertEqual(client.calls[1][2], {"saturation": "-2"})

    async def test_rejects_unsupported_values_before_writing(self):
        client = FakeClient()
        for field, value in (("h_mirror", 2), ("v_flip", True), ("resolution", 11)):
            with self.subTest(field=field), self.assertRaises(ValueError):
                await client.async_set(field, value)
        self.assertEqual(client.calls, [])

    async def test_rejected_write_reports_actual(self):
        client = FakeClient()

        async def request(method, path, **kwargs):
            return {"brightness": 0, "contrast": 0, "saturation": 0}

        client._request = request
        with self.assertRaisesRegex(client_module.CameraError, "actual value is 0"):
            await client.async_set("brightness", 1)
        with self.assertRaisesRegex(client_module.CameraError, "supported value for"):
            await client.async_set("resolution", 13)


if __name__ == "__main__":
    unittest.main()
