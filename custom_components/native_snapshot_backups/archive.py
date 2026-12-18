"""Streaming validation of a Home Assistant backup archive."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import re
import tarfile


class ValidationError(ValueError):
    """The archive cannot be used as a verified recovery point."""


@dataclass(frozen=True)
class ValidationResult:
    backup_id: str
    created_at: datetime
    paperless_file_count: int
    paperless_sha256: str
    components: tuple[str, ...]


_LIMIT = 8 * 1024 * 1024
_CHUNK = 1024 * 1024
# Apps whose data every home backup must contain.
REQUIRED_APPS = ("ca5234a0_paperless-ngx",)


def _name(name):
    while name.startswith("./"):
        name = name[2:]
    name = name.rstrip("/")
    if not name or name.startswith("/") or any(x in ("", ".", "..") for x in name.split("/")):
        raise ValidationError("Invalid archive path")
    return name


def _json(fileobj):
    data = fileobj.read(_LIMIT + 1)
    if len(data) > _LIMIT:
        raise ValidationError("Archive metadata too large")
    try:
        value = json.loads(data)
    except (ValueError, UnicodeError) as exc:
        raise ValidationError("Invalid archive metadata") from exc
    if not isinstance(value, dict):
        raise ValidationError("Invalid archive metadata")
    return value


def _date(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)", value):
        raise ValidationError("Invalid UTC timestamp")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError as exc:
        raise ValidationError("Invalid UTC timestamp") from exc


def _hash(fileobj):
    h = hashlib.sha256()
    size = 0
    while chunk := fileobj.read(_CHUNK):
        size += len(chunk)
        h.update(chunk)
    return size, h.hexdigest()


def _share(tar):
    entries = {}
    seen = set()
    for member in tar:
        if member.isdir() and member.name.rstrip("/") in ("", "."):
            continue
        name = _name(member.name)
        if name in seen:
            raise ValidationError("Duplicate Share archive member")
        seen.add(name)
        relative = name.removeprefix("share/")
        if relative in ("paperless", "paperless/media") and not member.isdir():
            raise ValidationError("Invalid Paperless media directory")
        if relative.startswith("paperless/media/"):
            if member.isdir():
                continue
            if not member.isfile():
                raise ValidationError("Non-regular Paperless media member")
            _, digest = _hash(tar.extractfile(member))
            entries[f"/share/{relative}"] = digest
    if not entries:
        raise ValidationError("Paperless media is missing or empty")
    lines = "".join(f"{digest}  {name}\n" for name, digest in sorted(entries.items()))
    return len(entries), hashlib.sha256(lines.encode()).hexdigest()


def _generic(tar):
    """Consume every regular member, recording whether component data exists."""
    seen = set()
    has_data = False
    for member in tar:
        if member.isdir() and member.name.rstrip("/") in ("", "."):
            continue
        name = _name(member.name)
        if name in seen:
            raise ValidationError("Duplicate component archive member")
        seen.add(name)
        if member.isfile():
            _hash(tar.extractfile(member))
            if name.startswith("data/"):
                has_data = True
    return has_data


def _declared_components(metadata):
    addons, folders = metadata.get("addons"), metadata.get("folders")
    if not isinstance(addons, list) or not isinstance(folders, list):
        raise ValidationError("Invalid backup component listing")
    app_slugs = []
    for addon in addons:
        if not isinstance(addon, dict) or not isinstance(addon.get("slug"), str):
            raise ValidationError("Invalid backup app listing")
        slug = addon["slug"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", slug):
            raise ValidationError("Invalid backup app slug")
        app_slugs.append(slug)
    if len(set(app_slugs)) != len(app_slugs):
        raise ValidationError("Duplicate backup app listing")
    folder_slugs = []
    for folder in folders:
        if not isinstance(folder, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*", folder):
            raise ValidationError("Invalid backup folder listing")
        folder_slugs.append(folder.replace("/", "_"))
    if len(set(folder_slugs)) != len(folder_slugs):
        raise ValidationError("Duplicate backup folder listing")
    if not set(REQUIRED_APPS).issubset(app_slugs) or "share" not in folder_slugs or not isinstance(metadata.get("homeassistant"), dict):
        raise ValidationError("Required components absent from backup metadata")
    if metadata.get("type") not in ("full", "partial"):
        raise ValidationError("Invalid backup type")
    return set(app_slugs) | set(folder_slugs) | {"homeassistant"}


class _TailReader:
    def __init__(self, source):
        self.source = source
        self.tail = b""

    def read(self, size=-1):
        chunk = self.source.read(size)
        self.tail = (self.tail + chunk)[-1024:]
        return chunk


def validate_archive(stream, *, password, expected_backup_id):
    """Validate a sequential outer tar; raise ValidationError on any failed check."""
    # Supervisor stores a plain outer tar and individually encrypted inner tars.
    from contextlib import nullcontext
    from securetar import SecureTarDecryptStream, SecureTarRootKeyContext

    try:
        metadata = None
        paperless = None
        seen = set()
        components = {}
        tracked = _TailReader(stream)
        with tarfile.open(fileobj=tracked, mode="r|") as outer:
            for member in outer:
                name = _name(member.name)
                if name in seen:
                    raise ValidationError("Duplicate outer archive member")
                seen.add(name)
                if name == "backup.json":
                    if not member.isfile():
                        raise ValidationError("Invalid backup metadata member")
                    metadata = _json(outer.extractfile(member))
                    continue
                if name.endswith(".tar.gz"):
                    component = name[:-7]
                elif name.endswith(".tar"):
                    component = name[:-4]
                else:
                    continue
                if "/" in component or not component:
                    raise ValidationError("Invalid backup component name")
                share = component == "share"
                if not member.isfile():
                    raise ValidationError("Invalid backup component")
                if component in components:
                    raise ValidationError("Duplicate backup component")
                source = outer.extractfile(member)
                decrypt = (SecureTarDecryptStream(source, ciphertext_size=member.size, root_key_context=SecureTarRootKeyContext(password))
                           if password else nullcontext(source))
                with decrypt as plaintext:
                    with tarfile.open(fileobj=plaintext, mode="r|gz" if name.endswith(".gz") else "r|") as inner:
                        if share:
                            paperless = _share(inner)
                        else:
                            components[component] = _generic(inner)
                    if share:
                        components[component] = True
                    # Tar readers can stop before the cipher's authenticated final frame.
                    while plaintext.read(_CHUNK):
                        pass
        while tracked.read(_CHUNK):
            pass
        if len(tracked.tail) != 1024 or tracked.tail != bytes(1024):
            raise ValidationError("Incomplete outer archive")
        if metadata is None or metadata.get("slug") != expected_backup_id:
            raise ValidationError("Backup identifier mismatch or metadata missing")
        declared = _declared_components(metadata)
        if not declared.issubset(components):
            raise ValidationError("Declared or required backup component missing")
        if not all(components.get(component) for component in ("homeassistant", *REQUIRED_APPS)):
            raise ValidationError("Home Assistant or Paperless application data missing")
        created = _date(metadata.get("date"))
        if paperless is None:
            raise ValidationError("Required backup component missing")
        return ValidationResult(expected_backup_id, created, paperless[0], paperless[1], tuple(sorted(seen)))
    except ValidationError:
        raise
    except Exception as exc:
        raise ValidationError("Cannot read or decrypt backup archive") from exc
