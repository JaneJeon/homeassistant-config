"""Local archive tests; no Home Assistant or deployment required."""

import importlib.util
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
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
        disk_usage = patch.object(archive.shutil, "disk_usage", return_value=SimpleNamespace(free=10 * 1024**3))
        self.disk_usage = disk_usage.start()
        self.addCleanup(disk_usage.stop)
        self.archive = archive.Archive(self.work, self.media)
        self.now = datetime(2026, 4, 3, 12, tzinfo=timezone.utc)

    def _legacy_frame(self, when, content):
        folder = self.archive.frames / when.date().isoformat()
        folder.mkdir(exist_ok=True)
        path = folder / f"{int(when.timestamp()):020d}_{when:%H%M%S%f}.jpg"
        path.write_bytes(content)
        return path

    def test_restart_keeps_one_capture_per_five_minute_slot(self):
        self.archive.store_frame(self.now, b"first")
        restarted = archive.Archive(self.work, self.media)
        restarted.store_frame(self.now + timedelta(minutes=3), b"second")
        self.assertEqual([p.read_bytes() for p in restarted.iter_day(self.now.date())], [b"first"])
        self.assertFalse(list(restarted.frames.glob("*/*.jpg")))
        self.disk_usage.assert_called_once_with(restarted.originals)

    def test_disk_guard_leaves_five_gib_after_writing_the_jpeg(self):
        self.disk_usage.return_value.free = archive.MIN_FREE_BYTES + 2
        self.archive.store_frame(self.now, b"ok")
        self.disk_usage.return_value.free -= 2
        with self.assertRaises(archive.DiskSpaceLow):
            self.archive.store_frame(self.now + timedelta(minutes=5), b"too large")
        self.assertEqual([p.read_bytes() for p in self.archive.iter_day(self.now.date())], [b"ok"])

    def test_initial_migration_imports_today_and_preserves_conflicting_copies(self):
        prior = self.now - timedelta(days=1)
        same = self._legacy_frame(prior, b"identical")
        self.archive.store_frame(prior, b"identical")
        conflict = self._legacy_frame(self.now, b"legacy frame")
        self.archive.store_frame(self.now, b"primary frame")
        later = self._legacy_frame(self.now + timedelta(minutes=5), b"later frame")

        for _ in range(2):
            with self.assertRaisesRegex(archive.LegacyFrameConflict, conflict.name):
                self.archive.migrate_legacy(self.now)
            self.assertEqual(conflict.read_bytes(), b"legacy frame")
            originals = self.archive.iter_day(self.now.date())
            self.assertEqual([p.read_bytes() for p in originals], [b"primary frame", b"later frame"])
            self.assertEqual(self.archive.iter_day(prior.date())[0].read_bytes(), b"identical")
            self.assertFalse(same.exists())
            self.assertFalse(later.exists())

    def test_migration_retries_if_links_cannot_be_synced(self):
        legacy = self._legacy_frame(self.now, b"original bytes")
        with patch.object(self.archive, "_sync_directory", side_effect=OSError("disk error")):
            with self.assertRaisesRegex(archive.ArchiveError, "disk error"):
                self.archive.migrate_legacy(self.now)
        self.assertEqual(legacy.read_bytes(), b"original bytes")
        self.archive.migrate_legacy(self.now)
        self.assertFalse(legacy.exists())
        self.assertEqual(self.archive.iter_day(self.now.date())[0].read_bytes(), b"original bytes")

    def test_migration_retains_first_capture_in_current_slot(self):
        self._legacy_frame(self.now, b"legacy capture")
        self.archive.maintain(self.now)
        self.assertEqual(self.archive.iter_day(self.now.date()), [])
        self.archive.migrate_legacy(self.now)
        self.archive.store_frame(self.now + timedelta(minutes=1), b"restart capture")
        self.assertEqual(self.archive.iter_day(self.now.date())[0].read_bytes(), b"legacy capture")

    def test_partial_migration_defers_daily_video_until_retry(self):
        old = self.now - timedelta(days=1)
        self._legacy_frame(old, b"copied")
        unreadable = self._legacy_frame(old + timedelta(minutes=5), b"retried")
        self._legacy_frame(self.now, b"healthy")
        rollover = self.now + timedelta(days=1)
        old_video = self.archive.daily / f"{old.date()}.mp4"
        healthy_video = self.archive.daily / f"{self.now.date()}.mp4"
        link = os.link

        def fail_one_link(source, target):
            if source == unreadable:
                raise PermissionError("could not copy the frame")
            link(source, target)

        def encode(frames, destination, fps):
            if destination == old_video:
                self.assertEqual([path.read_bytes() for path in frames], [b"copied", b"retried"])
            destination.write_bytes(b"video")

        with patch.object(self.archive, "_encode", side_effect=encode):
            with patch.object(archive.os, "link", side_effect=fail_one_link):
                with self.assertRaisesRegex(archive.ArchiveError, "could not copy the frame"):
                    self.archive.maintain(rollover)
            self.assertFalse(old_video.exists())
            self.assertTrue(healthy_video.exists())
            self.archive.maintain(rollover)
        self.assertTrue(old_video.exists())

    def test_failed_encode_preserves_frames_and_existing_video(self):
        self.archive.store_frame(self.now, b"frame")
        output = self.archive.daily / "2026-04-03.mp4"
        with patch.object(self.archive, "_run", side_effect=archive.ArchiveError("verify failed")):
            with self.assertRaises(archive.ArchiveError):
                self.archive.maintain(self.now + timedelta(days=1))
        self.assertFalse(output.exists())
        self.assertEqual(len(self.archive.iter_day(self.now.date())), 1)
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
        self.assertEqual(len(self.archive.iter_day(self.now.date())), 4)

    def test_originals_expire_after_365_completed_days(self):
        expired = self.now - timedelta(days=366)
        boundary = self.now - timedelta(days=365)
        self.archive.store_frame(expired, b"expired")
        self.archive.store_frame(boundary, b"keep")
        old_folder = self.archive.originals / str(expired.date())
        unknown = old_folder / "keep.jpg"
        unknown.write_bytes(b"unknown")
        target = self.archive.iter_day(boundary.date())[0]
        symlink = old_folder / target.name
        symlink.symlink_to(target)
        stray_day = self.archive.originals / str(expired.date() - timedelta(days=1))
        stray_day.symlink_to(target.parent, target_is_directory=True)

        with patch.object(self.archive, "_encode") as encode:
            self.archive.maintain(self.now)
        encode.assert_not_called()
        self.assertEqual(self.archive.iter_day(expired.date()), [])
        self.assertEqual(self.archive.iter_day(boundary.date()), [target])
        self.assertEqual(unknown.read_bytes(), b"unknown")
        self.assertTrue(symlink.is_symlink())
        self.assertTrue(stray_day.is_symlink())
        self.assertEqual(target.read_bytes(), b"keep")

    def test_retention_preserves_expired_original_with_legacy_conflict(self):
        expired = self.now - timedelta(days=366)
        self.archive.store_frame(expired, b"original frame")
        legacy = self._legacy_frame(expired, b"conflicting frame")
        with self.assertRaisesRegex(archive.ArchiveError, "legacy frames conflict"):
            self.archive.maintain(self.now)
        self.assertEqual(legacy.read_bytes(), b"conflicting frame")
        self.assertEqual(self.archive.iter_day(expired.date())[0].read_bytes(), b"original frame")

    def test_daylight_uses_epoch_slot_for_legacy_and_new_originals(self):
        sunrise = self.now.replace(hour=6)
        sunset = self.now.replace(hour=18)
        tz = timezone(timedelta(hours=9))
        def daylight(day):
            return sunrise.astimezone(tz), sunset.astimezone(tz)
        self.archive = archive.Archive(self.work, self.media, daylight=daylight)
        self._legacy_frame(sunrise - timedelta(minutes=5), b"dark morning")
        self._legacy_frame(sunrise, b"sunrise")
        self.archive.store_frame(self.now, b"daytime")
        self.archive.store_frame(sunset - timedelta(minutes=1), b"before sunset")
        self._legacy_frame(sunset, b"sunset")
        self.archive.migrate_legacy(self.now)

        expected = [b"sunrise", b"daytime", b"before sunset"]
        self.assertEqual([p.read_bytes() for p in self.archive.iter_day(self.now.date())], expected)
        self.assertEqual(len(list(self.archive.originals.glob("*/*.jpg"))), 5)
        daily = self.archive.daily / "2026-04-03.mp4"

        def encode(frames, destination, fps):
            if destination == daily:
                self.assertEqual([p.read_bytes() for p in frames], expected)
            destination.write_bytes(b"video")

        with patch.object(self.archive, "_encode", side_effect=encode) as run:
            self.archive.maintain(self.now + timedelta(days=1))
        self.assertEqual(run.call_count, 2)

    def test_night_only_day_does_not_encode(self):
        def daylight(day):
            return self.now.replace(hour=6), self.now.replace(hour=18)

        self.archive = archive.Archive(self.work, self.media, daylight=daylight)
        self._legacy_frame(self.now.replace(hour=1), b"night frame")
        with patch.object(self.archive, "_encode") as encode:
            self.archive.maintain(self.now + timedelta(days=1))
        encode.assert_not_called()
        self.assertEqual(self.archive.iter_day(self.now.date()), [])
        self.assertEqual(len(list(self.archive.originals.glob("*/*.jpg"))), 1)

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
        self.assertEqual(len(self.archive.iter_day(self.now.date())), 1)

    def test_matching_verified_video_is_hashed_once_after_restart(self):
        self.archive.store_frame(self.now, b"original")
        output = self.archive.daily / "2026-04-03.mp4"
        output.write_bytes(b"verified")
        (self.archive.verified / "2026-04-03.sha256").write_text(self.archive._file_hash(output))
        restarted = archive.Archive(self.work, self.media)
        rollover = self.now + timedelta(days=1)

        def encode(frames, destination, fps):
            self.assertNotEqual(destination, output)
            destination.write_bytes(b"growth")

        with (patch.object(restarted, "_encode", side_effect=encode),
              patch.object(restarted, "_file_hash", wraps=restarted._file_hash) as file_hash):
            restarted.maintain(rollover)
            restarted.maintain(rollover)
            file_hash.assert_called_once_with(output)
            output.write_bytes(b"modified")
            with self.assertRaisesRegex(archive.ArchiveError, "missing or changed"):
                restarted.maintain(rollover)
            self.assertEqual(file_hash.call_count, 2)
        self.assertEqual(output.read_bytes(), b"modified")

    def test_changed_previously_verified_daily_video_preserves_frames(self):
        self.archive.store_frame(self.now, b"original")
        output = self.archive.daily / "2026-04-03.mp4"
        output.write_bytes(b"truncated")
        (self.archive.verified / "2026-04-03.sha256").write_text("old hash")
        restarted = archive.Archive(self.work, self.media)
        with self.assertRaises(archive.ArchiveError):
            restarted.maintain(self.now + timedelta(days=1))
        self.assertEqual(len(restarted.iter_day(self.now.date())), 1)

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
        self.assertEqual(len(self.archive.iter_day(bad_day.date())), 1)
        self.assertFalse((self.archive.noon / f"{bad_day.date()}.jpg").exists())
        self.assertTrue((self.archive.noon / f"{self.now.date()}.jpg").exists())
        for video in (self.archive.daily / f"{self.now.date()}.mp4", self.archive.growth / "Plant growth.mp4"):
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-xerror", "-i", str(video), "-f", "null", "-"], check=True)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg and ffprobe required")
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
        self.assertEqual(len(self.archive.iter_day(self.now.date())), 3)
        details = subprocess.check_output(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames", "-show_entries",
             "stream=width,height,nb_read_frames", "-of", "csv=p=0", str(daily)],
            text=True,
        )
        self.assertEqual(details.strip(), "1600,1200,3")
        archive.Archive(self.work, self.media).maintain(self.now + timedelta(days=1))
        self.assertTrue(daily.exists())


if __name__ == "__main__":
    unittest.main()
