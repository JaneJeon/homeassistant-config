"""Durable time-lapse originals and atomic video publication."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import date, datetime, timedelta
import errno
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from threading import Event
from time import monotonic


MIN_FREE_BYTES = 5 * 1024**3
FFMPEG_TIMEOUT_SECONDS = 15 * 60
LONG_ENCODE_SECONDS_PER_FRAME = 4
ENCODE_OVERHEAD_BYTES = 16 * 1024**2
DAILY_RETENTION_DAYS = 30
ORIGINAL_RETENTION_DAYS = 365
FRAME_INTERVAL_SECONDS = 5 * 60
FRAME_NAME = re.compile(
    r"(-[0-9]{19}|[0-9]{20})_(?:[01][0-9]|2[0-3])[0-5][0-9][0-5][0-9][0-9]{6}\.jpg"
)


class ArchiveError(RuntimeError):
    """An archive operation could not be completed."""


class DiskSpaceLow(ArchiveError):
    """An archive write would use the free space reserve."""


class LegacyFrameConflict(ArchiveError):
    """A legacy frame and the original for the same slot have different bytes."""


class _LegacyMigrationError(ArchiveError):
    def __init__(self, failures: list[str], incomplete_days: set[date]) -> None:
        super().__init__("legacy frame migration failed: " + "; ".join(failures))
        self.incomplete_days = incomplete_days


class Archive:
    """Store current frames and publish completed local days on one shared instance."""

    def __init__(
        self,
        work_dir: Path,
        media_dir: Path,
        ffmpeg: str = "ffmpeg",
        *,
        daylight: Callable[[date], tuple[datetime, datetime]] | None = None,
    ) -> None:
        self.work_dir = Path(work_dir)
        self.media_dir = Path(media_dir)
        self.ffmpeg = ffmpeg
        self.daylight = daylight
        self.frames = self.work_dir / "frames"
        self.originals = self.work_dir / "originals"
        self.noon = self.work_dir / "noon"
        self.verified = self.work_dir / "verified"
        self.daily = self.media_dir / "Daily"
        self.growth = self.media_dir / "Plant growth"
        self.custom = self.media_dir / "Custom"
        self._encoding_stopped = Event()
        self._verified_stats: dict[date, tuple[tuple[int, ...], tuple[int, ...]]] = {}
        self._last_original_prune: date | None = None
        for directory in (self.frames, self.originals, self.noon, self.verified, self.daily, self.growth, self.custom):
            if directory.is_symlink():
                raise ArchiveError(f"archive directory is a symlink: {directory}")
            directory.mkdir(parents=True, exist_ok=True)
        # A stopped process can leave private scratch files, never public videos.
        for directory in self.work_dir.glob("encode-*"):
            if not directory.is_symlink() and directory.is_dir():
                shutil.rmtree(directory)
        for root, pattern in ((self.frames, "*/.wittcam-*"), (self.originals, "*/.wittcam-*"),
                              (self.noon, ".wittcam-*"), (self.daily, ".wittcam-*"),
                              (self.growth, ".wittcam-*"), (self.custom, ".wittcam-*"),
                              (self.verified, ".wittcam-*"),
                              (self.work_dir, ".wittcam-*")):
            for path in root.glob(pattern):
                if not path.parent.is_symlink() and not path.is_symlink() and path.is_file():
                    path.unlink()

    @staticmethod
    def _check_time(now: datetime) -> None:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("archive timestamps must be timezone-aware local datetimes")

    def _atomic_bytes(self, path: Path, data: bytes) -> None:
        parent_is_new = not path.parent.exists()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".wittcam-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
            os.replace(name, path)
            self._sync_directory(path.parent)
            if parent_is_new:
                self._sync_directory(path.parent.parent)
        finally:
            Path(name).unlink(missing_ok=True)

    @staticmethod
    def _sync_directory(path: Path) -> None:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def store_frame(self, now: datetime, jpeg: bytes) -> None:
        self._check_time(now)
        day = self.originals / now.date().isoformat()
        if day.is_symlink():
            raise ArchiveError(f"originals directory is a symlink: {day}")
        # The startup capture and the clock share a slot. A reload must not
        # speed up playback, and the two repeated fall-back hours are distinct.
        slot = int(now.timestamp()) // FRAME_INTERVAL_SECONDS * FRAME_INTERVAL_SECONDS
        local_slot = datetime.fromtimestamp(slot, now.tzinfo)
        path = day / f"{slot:020d}_{local_slot:%H%M%S%f}.jpg"
        if path.is_symlink():
            raise ArchiveError(f"original path is a symlink: {path}")
        if path.exists():
            if not path.is_file():
                raise ArchiveError(f"original path is not a file: {path}")
            return
        if shutil.disk_usage(self.originals).free - len(jpeg) < MIN_FREE_BYTES:
            raise DiskSpaceLow(f"storing a frame would leave less than {MIN_FREE_BYTES} bytes free")
        self._atomic_bytes(path, jpeg)

    @staticmethod
    def _frame_paths(folder: Path) -> Iterator[tuple[int, Path]]:
        if folder.is_symlink() or not folder.is_dir():
            return
        for path in folder.iterdir():
            match = FRAME_NAME.fullmatch(path.name)
            if match and not path.is_symlink() and path.is_file():
                slot = int(match[1])
                if slot % FRAME_INTERVAL_SECONDS == 0:
                    yield slot, path

    @staticmethod
    def _dated_directories(root: Path) -> Iterator[tuple[date, Path]]:
        for folder in sorted(root.iterdir()):
            try:
                day = date.fromisoformat(folder.name)
            except ValueError:
                continue
            if day.isoformat() == folder.name and not folder.is_symlink() and folder.is_dir():
                yield day, folder

    @staticmethod
    def _remove_empty(folder: Path) -> None:
        try:
            folder.rmdir()
        except OSError as exc:
            if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise

    def _migrate_legacy_through(self, latest: date) -> None:
        conflicts = []
        failures = []
        incomplete_days = set()
        for day, folder in self._dated_directories(self.frames):
            if day > latest:
                continue
            target = self.originals / folder.name
            if target.is_symlink():
                failures.append(f"originals directory is a symlink: {target}")
                incomplete_days.add(day)
                continue
            copied = []
            prior_failures = len(failures)
            try:
                pending = list(self._frame_paths(folder))
            except OSError as exc:
                failures.append(f"{folder}: {exc}")
                incomplete_days.add(day)
                continue
            for _, source in pending:
                original = target / source.name
                try:
                    target.mkdir(exist_ok=True)
                    try:
                        os.link(source, original)
                    except FileExistsError:
                        if (original.is_symlink() or not original.is_file()
                                or original.read_bytes() != source.read_bytes()):
                            conflicts.append(f"{folder.name}/{source.name}")
                            continue
                    copied.append(source)
                except OSError as exc:
                    failures.append(f"{source}: {exc}")
            try:
                if copied:
                    # Persist the original names before dropping the legacy names.
                    self._sync_directory(target)
                    self._sync_directory(self.originals)
                    for source in copied:
                        source.unlink()
                self._remove_empty(folder)
            except OSError as exc:
                failures.append(f"{folder}: {exc}")
            if len(failures) != prior_failures:
                incomplete_days.add(day)
        if conflicts:
            detail = "legacy frames conflict with originals: " + ", ".join(conflicts)
            if not failures:
                raise LegacyFrameConflict(detail)
            failures.append(detail)
        if failures:
            raise _LegacyMigrationError(failures, incomplete_days)

    def migrate_legacy(self, now: datetime) -> None:
        """Import pending frames through today before starting capture."""
        self._check_time(now)
        self._migrate_legacy_through(now.date())

    def iter_day(self, day: date) -> list[Path]:
        """Return the day's daylight originals in capture order."""
        slots = sorted(self._frame_paths(self.originals / day.isoformat()))
        if not slots or self.daylight is None:
            return [path for _, path in slots]
        sunrise, sunset = self.daylight(day)
        self._check_time(sunrise)
        self._check_time(sunset)
        first, stop = sunrise.timestamp(), sunset.timestamp()
        return [path for slot, path in slots if first <= slot < stop]

    def render_range(self, start: datetime, end: datetime, *, daily: bool = False) -> int:
        """Publish the selected daylight frames and return the number encoded."""
        self._check_encoding()
        try:
            self._check_time(start)
            self._check_time(end)
        except ValueError as exc:
            raise ArchiveError(str(exc)) from exc
        first, last = start.timestamp(), end.timestamp()
        if first > last:
            raise ArchiveError("the start must be at or before the end")
        date_difference = (end.date() - start.date()).days
        if date_difference > ORIGINAL_RETENTION_DAYS:
            raise ArchiveError(f"the start and end dates must be within {ORIGINAL_RETENTION_DAYS} days")

        destination = self.custom / "Latest.mp4"
        for path in (self.originals, self.custom, destination):
            if path.is_symlink():
                raise ArchiveError(f"archive path is a symlink: {path}")
        frames = []
        try:
            for offset in range(date_difference + 1):
                self._check_encoding()
                day = start.date() + timedelta(days=offset)
                selected = [path for path in self.iter_day(day)
                            if first <= int(path.name.split("_", 1)[0]) <= last]
                if daily and selected:
                    frames.append(min(selected, key=self._distance_from_noon))
                else:
                    frames.extend(selected)
            if not frames:
                raise ArchiveError("there are no daylight originals in the selected range")

            jpeg_bytes = sum(path.stat().st_size for path in frames)
            # Leave headroom for the muxer's final packet and MP4 index after its size limit.
            max_output_bytes = shutil.disk_usage(self.custom).free - MIN_FREE_BYTES - ENCODE_OVERHEAD_BYTES
            if max_output_bytes < jpeg_bytes:
                raise DiskSpaceLow("there is not enough space to render this range and keep 5 GiB free")

            timeout = max(FFMPEG_TIMEOUT_SECONDS, len(frames) * LONG_ENCODE_SECONDS_PER_FRAME)
            self._encode(frames, destination, 4 if daily else 12, max_output_bytes=max_output_bytes, timeout=timeout)
        except OSError as exc:
            raise ArchiveError(f"could not render custom video: {exc}") from exc
        return len(frames)

    def stop_encoding(self) -> None:
        """Stop active and queued encodes when this archive is unloaded."""
        self._encoding_stopped.set()

    def _check_encoding(self) -> None:
        if self._encoding_stopped.is_set():
            raise ArchiveError("video encoding stopped because WittCam is unloading")

    def _encode(
        self,
        frames: list[Path],
        destination: Path,
        fps: int,
        *,
        max_output_bytes: int | None = None,
        timeout: int = FFMPEG_TIMEOUT_SECONDS,
    ) -> None:
        """Verify every encoded frame before replacing the public video."""
        self._check_encoding()
        fd, name = tempfile.mkstemp(prefix=".wittcam-", suffix=".tmp", dir=destination.parent)
        os.close(fd)
        temp = Path(name)
        try:
            with tempfile.NamedTemporaryFile(mode="w", prefix=".wittcam-", dir=self.work_dir) as manifest:
                # Relative file names allow FFmpeg's safe mode and need one scratch inode per video.
                manifest.write("ffconcat version 1.0\n")
                for source in frames:
                    self._check_encoding()
                    if source.is_symlink() or source.parent.is_symlink():
                        raise ArchiveError(f"source frame is a symlink: {source}")
                    relative = source.relative_to(self.work_dir).as_posix()
                    manifest.write(f"file {relative}\nduration {1 / fps:.9f}\n")
                manifest.flush()
                command = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                           "-xerror", "-threads", "1", "-filter_threads", "1", "-r", str(fps),
                           "-f", "concat", "-safe", "1", "-protocol_whitelist", "file",
                           "-format_whitelist", "concat,image2,jpeg_pipe,mjpeg", "-i", manifest.name, "-vf",
                           "scale=1600:1200:force_original_aspect_ratio=decrease:force_divisible_by=2,"
                           "pad=1600:1200:(ow-iw)/2:(oh-ih)/2,setsar=1", "-c:v", "libx264", "-preset", "veryfast",
                           "-threads", "1", "-pix_fmt", "yuv420p", "-movflags", "+faststart"]
                if max_output_bytes is not None:
                    command.extend(["-fs", str(max_output_bytes)])
                command.extend(["-f", "mp4", str(temp)])
                self._run(command, "encode", timeout=timeout)
            result = self._run([self.ffmpeg, "-hide_banner", "-loglevel", "error", "-xerror",
                                "-threads", "1", "-i", str(temp), "-map", "0:v:0",
                                "-progress", "pipe:1", "-stats_period", "60", "-f", "null", "-"],
                               "verify", timeout=timeout)
            decoded = 0
            for line in result.stdout.splitlines():
                if line.startswith(b"frame="):
                    decoded = int(line.removeprefix(b"frame="))
            if decoded != len(frames):
                raise ArchiveError(f"verification decoded {decoded} frames, expected {len(frames)}")
            self._check_encoding()
            os.replace(temp, destination)
        finally:
            temp.unlink(missing_ok=True)

    def _run(
        self, command: list[str], operation: str, *, timeout: int = FFMPEG_TIMEOUT_SECONDS
    ) -> subprocess.CompletedProcess:
        self._check_encoding()
        deadline = monotonic() + timeout
        try:
            with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as process:
                try:
                    while True:
                        self._check_encoding()
                        remaining = deadline - monotonic()
                        if remaining <= 0:
                            raise ArchiveError(f"ffmpeg {operation} timed out after {timeout} seconds")
                        try:
                            stdout, stderr = process.communicate(timeout=min(1, remaining))
                        except subprocess.TimeoutExpired:
                            continue
                        break
                finally:
                    if process.poll() is None:
                        process.kill()
        except OSError as exc:
            raise ArchiveError(f"ffmpeg {operation} failed: {exc}") from exc
        self._check_encoding()
        if process.returncode:
            detail = stderr.decode(errors="replace").strip()
            raise ArchiveError(f"ffmpeg {operation} failed: {detail}")
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)

    @staticmethod
    def _file_hash(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _file_stat(path: Path) -> tuple[int, ...]:
        stat = path.stat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    def _check_verified(self, day: date, output: Path, marker: Path) -> None:
        if not output.is_file() or output.is_symlink() or marker.is_symlink():
            raise ArchiveError(f"verified daily video is missing or changed: {output}")
        stats = self._file_stat(output), self._file_stat(marker)
        if self._verified_stats.get(day) != stats:
            if self._file_hash(output).encode() != marker.read_bytes():
                raise ArchiveError(f"verified daily video is missing or changed: {output}")
            self._verified_stats[day] = stats

    @staticmethod
    def _distance_from_noon(path: Path) -> int:
        # The name carries local clock time separately from its epoch sort key.
        clock = path.stem.split("_", 1)[1]
        seconds = int(clock[:2]) * 3600 + int(clock[2:4]) * 60 + int(clock[4:6])
        return abs((seconds - 12 * 3600) * 1_000_000 + int(clock[6:12]))

    def _finish_day(self, day: date) -> None:
        noon = self.noon / f"{day.isoformat()}.jpg"
        output = self.daily / f"{day.isoformat()}.mp4"
        marker = self.verified / f"{day.isoformat()}.sha256"
        verified = marker.exists() or marker.is_symlink()
        if verified:
            self._check_verified(day, output, marker)
            if noon.exists():
                return
        frames = self.iter_day(day)
        if not frames:
            return
        if not verified:
            # A photo from an earlier failed attempt could be corrupt.
            noon.unlink(missing_ok=True)
            self._encode(frames, output, 12)
            self._atomic_bytes(marker, self._file_hash(output).encode())
            self._verified_stats[day] = self._file_stat(output), self._file_stat(marker)
        nearest = min(frames, key=self._distance_from_noon)
        if self._distance_from_noon(nearest) <= 2 * 3600 * 1_000_000:
            self._atomic_bytes(noon, nearest.read_bytes())

    def _expire_originals(self, today: date) -> None:
        if today == self._last_original_prune:
            return
        cutoff = today - timedelta(days=ORIGINAL_RETENTION_DAYS)
        for day, folder in self._dated_directories(self.originals):
            if day >= cutoff:
                break
            for _, frame in self._frame_paths(folder):
                legacy = self.frames / folder.name / frame.name
                if not legacy.exists() and not legacy.is_symlink():
                    frame.unlink()
            self._remove_empty(folder)
        self._last_original_prune = today

    def maintain(self, now: datetime) -> None:
        self._check_time(now)
        self._check_encoding()
        today = now.date()
        failures = []
        days_to_encode = [today - timedelta(days=offset) for offset in range(DAILY_RETENTION_DAYS, 0, -1)]
        try:
            self._migrate_legacy_through(today - timedelta(days=1))
        except _LegacyMigrationError as exc:
            failures.append(str(exc))
            days_to_encode = [day for day in days_to_encode if day not in exc.incomplete_days]
        except LegacyFrameConflict as exc:
            failures.append(str(exc))
        except OSError as exc:
            failures.append(str(exc))
            days_to_encode = []
        cutoff = today - timedelta(days=DAILY_RETENTION_DAYS)
        for day in days_to_encode:
            self._check_encoding()
            try:
                self._finish_day(day)
            except (ArchiveError, OSError) as exc:
                failures.append(f"{day}: {exc}")
        self._check_encoding()
        for video in self.daily.glob("*.mp4"):
            try:
                day = date.fromisoformat(video.stem)
            except ValueError:
                continue
            if day < cutoff:
                video.unlink()
                (self.verified / f"{day.isoformat()}.sha256").unlink(missing_ok=True)
                self._verified_stats.pop(day, None)
        try:
            self._expire_originals(today)
        except OSError as exc:
            failures.append(f"original retention: {exc}")
        selected = []
        for photo in sorted(self.noon.glob("*.jpg")):
            try:
                day = date.fromisoformat(photo.stem)
            except ValueError:
                continue
            if today - timedelta(days=56) <= day < today:
                selected.append(photo)
        marker = self.work_dir / "growth-signature"
        output = self.growth / "Plant growth.mp4"
        try:
            if not selected:
                output.unlink(missing_ok=True)
                marker.unlink(missing_ok=True)
            else:
                digest = hashlib.sha256()
                for photo in selected:
                    digest.update(photo.name.encode())
                signature = digest.hexdigest()
                if not output.exists() or not marker.exists() or marker.read_text() != signature:
                    self._encode(selected, output, 4)
                    self._atomic_bytes(marker, signature.encode())
        except (ArchiveError, OSError) as exc:
            failures.append(f"plant growth: {exc}")
        if failures:
            raise ArchiveError("archive maintenance failed: " + "; ".join(failures))
