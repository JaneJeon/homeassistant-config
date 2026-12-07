"""Durable local time-lapse staging and atomic video publication."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


MAX_PENDING_BYTES = 1024**3
FFMPEG_TIMEOUT_SECONDS = 300


class ArchiveError(RuntimeError):
    """An archive operation could not be completed."""


class PendingFramesFull(ArchiveError):
    """The pending frame limit would be exceeded."""


class Archive:
    """Store frames and publish completed local days; calls must be serialized."""

    def __init__(self, work_dir: Path, media_dir: Path, ffmpeg: str = "ffmpeg") -> None:
        self.work_dir = Path(work_dir)
        self.media_dir = Path(media_dir)
        self.ffmpeg = ffmpeg
        self.frames = self.work_dir / "frames"
        self.noon = self.work_dir / "noon"
        self.verified = self.work_dir / "verified"
        self.daily = self.media_dir / "Daily"
        self.growth = self.media_dir / "Plant growth"
        for directory in (self.frames, self.noon, self.verified, self.daily, self.growth):
            directory.mkdir(parents=True, exist_ok=True)
        # A stopped process can leave private scratch files, never public videos.
        for directory in self.work_dir.glob("encode-*"):
            if directory.is_dir():
                shutil.rmtree(directory)
        for root in (self.frames, self.noon, self.daily, self.growth, self.work_dir):
            for path in root.glob("**/.wittcam-*"):
                if path.is_file():
                    path.unlink()

    @staticmethod
    def _check_time(now: datetime) -> None:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("archive timestamps must be timezone-aware local datetimes")

    @staticmethod
    def _atomic_bytes(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".wittcam-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
            os.replace(name, path)
        finally:
            Path(name).unlink(missing_ok=True)

    def store_frame(self, now: datetime, jpeg: bytes) -> None:
        self._check_time(now)
        day = self.frames / now.date().isoformat()
        # The startup capture and the clock share a slot. A reload must not
        # speed up playback, and the two repeated fall-back hours are distinct.
        slot = int(now.timestamp()) // 300 * 300
        local_slot = datetime.fromtimestamp(slot, now.tzinfo)
        path = day / f"{slot:020d}_{local_slot:%H%M%S%f}.jpg"
        if path.exists():
            return
        pending = sum(p.stat().st_size for p in self.frames.glob("*/*.jpg"))
        if pending + len(jpeg) > MAX_PENDING_BYTES:
            raise PendingFramesFull(f"pending frames would exceed {MAX_PENDING_BYTES} bytes")
        self._atomic_bytes(path, jpeg)

    def _encode(self, frames: list[Path], destination: Path, fps: int) -> None:
        """Verify every encoded frame before replacing the public video."""
        fd, name = tempfile.mkstemp(prefix=".wittcam-", suffix=".tmp", dir=destination.parent)
        os.close(fd)
        temp = Path(name)
        try:
            with tempfile.TemporaryDirectory(prefix="encode-", dir=self.work_dir) as scratch:
                scratch_path = Path(scratch)
                for index, source in enumerate(frames):
                    (scratch_path / f"{index:08d}.jpg").symlink_to(source.resolve())
                command = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                           "-xerror", "-threads", "1", "-framerate", str(fps), "-i",
                           str(scratch_path / "%08d.jpg"), "-vf",
                           "pad=ceil(iw/2)*2:ceil(ih/2)*2", "-c:v", "libx264",
                           "-threads", "1", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                           "-f", "mp4", str(temp)]
                self._run(command, "encode")
                result = self._run([self.ffmpeg, "-hide_banner", "-loglevel", "error", "-xerror",
                                    "-threads", "1", "-i", str(temp), "-map", "0:v:0",
                                    "-f", "framemd5", "-"], "verify")
                decoded = sum(1 for line in result.stdout.splitlines() if line and not line.startswith(b"#"))
                if decoded != len(frames):
                    raise ArchiveError(f"verification decoded {decoded} frames, expected {len(frames)}")
            os.replace(temp, destination)
        finally:
            temp.unlink(missing_ok=True)

    @staticmethod
    def _run(command: list[str], operation: str) -> subprocess.CompletedProcess:
        try:
            result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
                                    timeout=FFMPEG_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired as exc:
            raise ArchiveError(f"ffmpeg {operation} timed out after {FFMPEG_TIMEOUT_SECONDS} seconds") from exc
        except OSError as exc:
            raise ArchiveError(f"ffmpeg {operation} failed: {exc}") from exc
        if result.returncode:
            detail = result.stderr.decode(errors="replace").strip()
            raise ArchiveError(f"ffmpeg {operation} failed: {detail}")
        return result

    @staticmethod
    def _file_hash(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _finish_day(self, day: date, folder: Path) -> None:
        frames = sorted(folder.glob("*.jpg"))
        if not frames:
            folder.rmdir()
            return
        # Local clock time is encoded separately from the UTC sort key.
        def distance(path: Path) -> int:
            clock = path.stem.split("_", 1)[1]
            value = (int(clock[:2]) * 3600 + int(clock[2:4]) * 60 + int(clock[4:6])) * 1_000_000 + int(clock[6:12])
            return abs(value - 12 * 3600 * 1_000_000)

        nearest = min(frames, key=distance)
        noon = self.noon / f"{day.isoformat()}.jpg"
        output = self.daily / f"{day.isoformat()}.mp4"
        marker = self.verified / f"{day.isoformat()}.sha256"
        if marker.exists():
            if not output.exists() or self._file_hash(output) != marker.read_text():
                raise ArchiveError(f"verified daily video is missing or changed: {output}")
        else:
            # A photo from an earlier failed attempt is not validated either.
            noon.unlink(missing_ok=True)
            # An existing file without our verification record may be unrelated or
            # truncated. Re-encode from staged originals before removing anything.
            self._encode(frames, output, 12)
            self._atomic_bytes(marker, self._file_hash(output).encode())
        # The verified video covers all source frames. Save the selected photo
        # before deleting any originals, so a restart can finish this step.
        if distance(nearest) <= 2 * 3600 * 1_000_000 and not noon.exists():
            self._atomic_bytes(noon, nearest.read_bytes())
        for frame in frames:
            frame.unlink()
        folder.rmdir()

    def maintain(self, now: datetime) -> None:
        self._check_time(now)
        today = now.date()
        failures = []
        for folder in sorted(self.frames.iterdir()):
            if not folder.is_dir():
                continue
            try:
                day = date.fromisoformat(folder.name)
            except ValueError:
                continue
            if day < today:
                try:
                    self._finish_day(day, folder)
                except (ArchiveError, OSError) as exc:
                    failures.append(f"{day}: {exc}")
        for video in self.daily.glob("*.mp4"):
            try:
                day = date.fromisoformat(video.stem)
            except ValueError:
                continue
            if day < today - timedelta(days=30):
                video.unlink()
                (self.verified / f"{day.isoformat()}.sha256").unlink(missing_ok=True)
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
