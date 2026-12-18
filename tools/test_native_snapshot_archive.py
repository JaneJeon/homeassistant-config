"""Recovery-point validation against real SecureTar archives."""
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tarfile

import pytest
from securetar import SecureTarArchive

spec = importlib.util.spec_from_file_location("snapshot_archive", Path(__file__).parents[1] / "custom_components/native_snapshot_backups/archive.py")
archive = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = archive
spec.loader.exec_module(archive)
# Apps the validator does not require. A backup may still contain them.
PAPERLESS = "ca5234a0_paperless-ngx"
VICTORIA = ("894a6dc5_victoria-metrics", "894a6dc5_victoria-logs")


def add(tar, name, value, kind=None):
    info = tarfile.TarInfo(name)
    if kind:
        info.type = kind
        info.linkname = "elsewhere"
        tar.addfile(info)
    else:
        info.size = len(value)
        tar.addfile(info, io.BytesIO(value))


def make(version=3, flaw=None, apps=()):
    output = io.BytesIO()
    with SecureTarArchive(fileobj=output, mode="w", password="test password", create_version=version) as outer:
        for slug in apps:
            if flaw == "missing_app" and slug == apps[-1]:
                continue
            if flaw == "corrupt_app" and slug == apps[-1]:
                add(outer.tar, slug + ".tar.gz", b"corrupt encrypted data")
                continue
            with outer.create_tar(f"{slug}.tar.gz") as inner:
                if flaw == "empty_app":
                    add(inner, slug + ".json", b"{}")
                else:
                    add(inner, "data/db.sqlite3", b"fixture")
                if slug in VICTORIA:
                    # An export older than the backup: the validator does not look inside.
                    add(inner, "data/backup/manifest.json", json.dumps(dict(snapshot_started_at="2026-10-29T12:00:00.000000Z")).encode())
                if flaw == "traversal": add(inner, "data/../outside", b"bad")
                if flaw == "duplicate": add(inner, "data/db.sqlite3", b"fixture")
        for component in ("homeassistant", "supervisor"):
            if flaw == "missing_" + component:
                continue
            if flaw == "corrupt_generic" and component == "supervisor":
                add(outer.tar, component + ".tar.gz", b"corrupt encrypted data")
                continue
            with outer.create_tar(component + ".tar.gz") as inner:
                if component == "supervisor":
                    add(inner, "mounts.json", b"{}")
                elif flaw == "empty_homeassistant":
                    add(inner, "homeassistant.json", b"{}")
                else:
                    add(inner, "data/configuration.yaml", b"fixture")
        with outer.create_tar("share.tar.gz") as share:
            if flaw == "empty_media":
                add(share, "share/other/a.txt", b"not paperless")
            else:
                add(share, "share/paperless/media/a.txt", b"paperless")
            if flaw == "symlink_media": add(share, "share/paperless/media/link", b"", tarfile.SYMTYPE)
        addons = [dict(slug=slug, name=slug, version="1.0.0") for slug in apps]
        if flaw == "listed_missing_addon":
            addons.append(dict(slug="abcdef01_extra", name="Extra", version="1.0.0"))
        if flaw == "listed_missing_folder":
            folders = ["share", "ssl"]
        elif flaw == "unlisted_share":
            folders = []
        else:
            folders = ["share"]
        metadata = dict(slug="example", name="Fixture", type="partial", date="2026-10-30T12:00:00Z", protected=True, compressed=True, homeassistant=dict(version="2026.10.4"), addons=addons, folders=folders)
        if flaw == "missing_supervisor": metadata["date"] = "2026-10-30T12:00:00+00:00"
        add(outer.tar, "backup.json", json.dumps(metadata).encode())
    return output.getvalue()


def validate(data, password="test password", backup_id="example"):
    return archive.validate_archive(io.BytesIO(data), password=password, expected_backup_id=backup_id)


def assert_paperless_media(result):
    assert result.paperless_file_count == 1
    expected = hashlib.sha256(b"paperless").hexdigest() + "  /share/paperless/media/a.txt\n"
    assert result.paperless_sha256 == hashlib.sha256(expected.encode()).hexdigest()


@pytest.mark.parametrize("version", [2, 3])
def test_backup_without_apps_validates(version):
    result = validate(make(version))
    assert result.backup_id == "example"
    assert_paperless_media(result)
    assert result.components == ("backup.json", "homeassistant.tar.gz", "share.tar.gz", "supervisor.tar.gz")


@pytest.mark.parametrize("apps", [(PAPERLESS,), VICTORIA, (PAPERLESS, *VICTORIA)])
def test_backup_with_listed_apps_validates(apps):
    result = validate(make(apps=apps))
    assert_paperless_media(result)
    assert {slug + ".tar.gz" for slug in apps} <= set(result.components)


def test_listed_app_needs_no_data():
    result = validate(make(flaw="empty_app", apps=(PAPERLESS,)))
    assert PAPERLESS + ".tar.gz" in result.components


@pytest.mark.parametrize("flaw, apps, reason", [
    ("missing_homeassistant", (), "Declared or required backup component missing"),
    ("missing_app", (PAPERLESS,), "Declared or required backup component missing"),
    ("missing_app", VICTORIA, "Declared or required backup component missing"),
    ("listed_missing_addon", (), "Declared or required backup component missing"),
    ("listed_missing_folder", (), "Declared or required backup component missing"),
    ("unlisted_share", (), "Required components absent from backup metadata"),
    ("empty_homeassistant", (), "Home Assistant data missing"),
    ("empty_media", (), "Paperless media is missing or empty"),
    ("symlink_media", (), "Non-regular Paperless media member"),
    ("corrupt_generic", (), "Cannot read or decrypt backup archive"),
    ("corrupt_app", (PAPERLESS,), "Cannot read or decrypt backup archive"),
    ("traversal", (PAPERLESS,), "Invalid archive path"),
    ("duplicate", (PAPERLESS,), "Duplicate component archive member"),
])
def test_rejects_bad_backup(flaw, apps, reason):
    with pytest.raises(archive.ValidationError, match=f"^{reason}$"):
        validate(make(flaw=flaw, apps=apps))


def test_optional_supervisor_archive():
    result = validate(make(flaw="missing_supervisor"))
    assert result.backup_id == "example"


def test_wrong_backup_id():
    with pytest.raises(archive.ValidationError, match="^Backup identifier mismatch or metadata missing$"):
        validate(make(), backup_id="another")


def test_wrong_key_and_truncated_archive():
    data = make()
    with pytest.raises(archive.ValidationError):
        validate(data, "wrong password")
    with pytest.raises(archive.ValidationError):
        validate(data[:len(data)//2])
    with pytest.raises(archive.ValidationError):
        validate(data[:-10240])
