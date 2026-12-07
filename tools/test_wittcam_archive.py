"""Local archive tests; no Home Assistant or deployment required."""

import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("wittcam_archive", Path(__file__).resolve().parents[1] / "custom_components/wittcam/archive.py")
archive = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(archive)


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.work = self.root / "work"
        self.media = self.root / "media"
        self.archive = archive.Archive(self.work, self.media)
        self.now = datetime(2026, 4, 3, 12, tzinfo=timezone.utc)

    def test_restart_keeps_one_capture_per_five_minute_slot(self):
        self.archive.store_frame(self.now, b"first")
        restarted = archive.Archive(self.work, self.media)
        restarted.store_frame(self.now + timedelta(minutes=3), b"second")
        self.assertEqual([p.read_bytes() for p in restarted.frames.glob("*/*.jpg")], [b"first"])

    def test_cap_counts_all_pending_days_after_restart(self):
        self.archive.store_frame(self.now, b"1234")
        self.archive.store_frame(self.now - timedelta(days=1), b"123")
        restarted = archive.Archive(self.work, self.media)
        with patch.object(archive, "MAX_PENDING_BYTES", 8):
            with self.assertRaises(archive.PendingFramesFull):
                restarted.store_frame(self.now + timedelta(minutes=5), b"12")
        self.assertEqual(sum(p.stat().st_size for p in restarted.frames.glob("*/*.jpg")), 7)

    def test_failed_encode_preserves_frames_and_existing_video(self):
        self.archive.store_frame(self.now, b"frame")
        output = self.archive.daily / "2026-04-03.mp4"
        with patch.object(self.archive, "_run", side_effect=archive.ArchiveError("verify failed")):
            with self.assertRaises(archive.ArchiveError):
                self.archive.maintain(self.now + timedelta(days=1))
        self.assertFalse(output.exists())
        self.assertEqual(len(list(self.archive.frames.glob("*/*.jpg"))), 1)
        self.assertFalse(list(self.archive.daily.glob(".wittcam-*")))

    def test_retention_selection_and_retry(self):
        for hour, body in ((9, b"nine"), (11, b"eleven"), (12, b"noon"), (15, b"fifteen")):
            self.archive.store_frame(self.now.replace(hour=hour), body)
        old = self.archive.daily / "2026-03-04.mp4"
        old.write_bytes(b"old")
        cutoff = self.archive.daily / "2026-03-05.mp4"
        cutoff.write_bytes(b"cutoff")
        ancient_photo = self.archive.noon / "2025-01-01.jpg"
        ancient_photo.write_bytes(b"retain")
        calls = []
        def encode(frames, destination, fps):
            calls.append((list(frames), destination, fps))
            destination.write_bytes(b"video")
        with patch.object(self.archive, "_encode", side_effect=encode):
            self.archive.maintain(self.now + timedelta(days=1))
            self.archive.maintain(self.now + timedelta(days=1))
        self.assertEqual((self.archive.noon / "2026-04-03.jpg").read_bytes(), b"noon")
        self.assertTrue(ancient_photo.exists())
        self.assertFalse(old.exists())
        self.assertTrue(cutoff.exists())
        self.assertEqual([call[2] for call in calls], [12, 4])
        self.assertEqual(len(calls[1][0]), 1)
        self.assertFalse(list(self.archive.frames.glob("*/*.jpg")))

    def test_unverified_existing_daily_video_is_reencoded(self):
        self.archive.store_frame(self.now, b"original")
        output = self.archive.daily / "2026-04-03.mp4"
        output.write_bytes(b"truncated")
        def encode(frames, destination, fps):
            self.assertEqual(frames[0].read_bytes(), b"original")
            destination.write_bytes(b"verified")
        with patch.object(self.archive, "_encode", side_effect=encode):
            self.archive.maintain(self.now + timedelta(days=1))
        self.assertEqual(output.read_bytes(), b"verified")
        self.assertFalse(list(self.archive.frames.glob("*/*.jpg")))

    def test_changed_previously_verified_daily_video_preserves_frames(self):
        self.archive.store_frame(self.now, b"original")
        output = self.archive.daily / "2026-04-03.mp4"
        output.write_bytes(b"truncated")
        (self.archive.verified / "2026-04-03.sha256").write_text("old hash")
        restarted = archive.Archive(self.work, self.media)
        with self.assertRaises(archive.ArchiveError):
            restarted.maintain(self.now + timedelta(days=1))
        self.assertEqual(len(list(restarted.frames.glob("*/*.jpg"))), 1)

    def test_ffmpeg_timeout_is_reported(self):
        with patch.object(archive.subprocess, "run", side_effect=subprocess.TimeoutExpired("ffmpeg", 1)):
            with self.assertRaisesRegex(archive.ArchiveError, "timed out"):
                self.archive._run(["ffmpeg"], "encode")

    def test_verify_failure_does_not_replace_published_video(self):
        source = self.work / "source.jpg"
        source.write_bytes(b"source")
        output = self.archive.growth / "Plant growth.mp4"
        output.write_bytes(b"last good video")
        with patch.object(self.archive, "_run", side_effect=[subprocess.CompletedProcess([], 0, b"", b""), archive.ArchiveError("verify failed")]):
            with self.assertRaises(archive.ArchiveError):
                self.archive._encode([source], output, 4)
        self.assertEqual(output.read_bytes(), b"last good video")
        self.assertFalse(list(self.archive.growth.glob(".wittcam-*")))

    def test_growth_expires_but_photos_remain(self):
        old_photo = self.archive.noon / "2026-02-01.jpg"
        old_photo.write_bytes(b"photo")
        output = self.archive.growth / "Plant growth.mp4"
        output.write_bytes(b"stale video")
        self.archive.maintain(self.now)
        self.assertTrue(old_photo.exists())
        self.assertFalse(output.exists())

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg unavailable")
    def test_corrupt_day_does_not_block_later_day_and_growth(self):
        jpeg = self.root / "sample.jpg"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=green:s=32x32", "-frames:v", "1", "-threads", "1", str(jpeg)], check=True)
        bad_day = self.now - timedelta(days=1)
        self.archive.store_frame(bad_day, b"\xff\xd8broken\xff\xd9")
        # Simulate a photo left by an earlier failed archive attempt.
        (self.archive.noon / f"{bad_day.date()}.jpg").write_bytes(b"poison")
        self.archive.store_frame(self.now, jpeg.read_bytes())
        with self.assertRaisesRegex(archive.ArchiveError, str(bad_day.date())):
            self.archive.maintain(self.now + timedelta(days=1))
        self.assertEqual(len(list((self.archive.frames / str(bad_day.date())).glob("*.jpg"))), 1)
        self.assertFalse((self.archive.noon / f"{bad_day.date()}.jpg").exists())
        self.assertTrue((self.archive.noon / f"{self.now.date()}.jpg").exists())
        for video in (self.archive.daily / f"{self.now.date()}.mp4", self.archive.growth / "Plant growth.mp4"):
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-xerror", "-i", str(video), "-f", "null", "-"], check=True)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg unavailable")
    def test_real_ffmpeg_rollover_and_restart(self):
        # Changing the camera resolution during a day must preserve every frame.
        for offset, size in enumerate(("64x48", "48x32", "32x24")):
            jpeg = self.root / f"sample-{offset}.jpg"
            subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                 "-i", f"color=green:s={size}", "-frames:v", "1", "-threads", "1", str(jpeg)],
                check=True,
            )
            self.archive.store_frame(self.now + timedelta(minutes=5 * offset), jpeg.read_bytes())
        self.archive.maintain(self.now + timedelta(days=1))
        daily = self.archive.daily / "2026-04-03.mp4"
        growth = self.archive.growth / "Plant growth.mp4"
        self.assertTrue(daily.exists())
        self.assertTrue(growth.exists())
        self.assertFalse(list(self.archive.frames.glob("*/*.jpg")))
        archive.Archive(self.work, self.media).maintain(self.now + timedelta(days=1))
        self.assertTrue(daily.exists())


if __name__ == "__main__":
    unittest.main()
