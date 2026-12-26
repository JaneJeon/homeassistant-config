"""Run the restore command end to end against a pretend guest and synthetic backups.

Each test starts verify_native_restore.py as its own process. The backups are real
encrypted SecureTar archives with made-up contents. fake_restore_guest.py stands in
for the VM: it unpacks whichever archive it is told to, so a wrong restore here is a
guest that holds something else while Supervisor reports success.
"""
import io
import itertools
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading

import pytest
from securetar import SecureTarArchive

sys.path.insert(0, str(Path(__file__).parent))
import fake_restore_guest as fake  # noqa: E402

VERIFIER = Path(__file__).with_name("verify_native_restore.py")
PASSWORD = "synthetic backup key"
METRICS, LOGS = fake.METRICS, fake.LOGS
PAPERLESS = "ca5234a0_paperless-ngx"
CHECKED = (METRICS, LOGS, PAPERLESS)
OTHERS = {"core_mosquitto": "7.1.0", "abcdef01_example": "2.0.0"}
MEDIA = {"documents/a.pdf": b"first document", "documents/b.pdf": b"second document"}
HISTORY = {
    METRICS: {"1000": "960", "2000": "961", "3000": "240"},
    LOGS: {"2026-10-29T12:00:00Z": "14628", "2026-10-23T12:00:00Z": "23314"},
}
NOT_CHECKED = "Not checked, because this backup does not list the app: "


def history_queries():
    metrics = [
        {"kind": "metrics", "days_ago": days, "path": "/api/v1/query", "skipped": False,
         "params": {"query": "sum(count_over_time(up[1h]))", "time": moment}, "expected": HISTORY[METRICS][moment]}
        for days, moment in ((1, "1000"), (7, "2000"), (30, "3000"))
    ]
    logs = [
        {"kind": "logs", "days_ago": days, "path": "/select/logsql/query", "skipped": False,
         "params": {"query": "* | stats count() as rows", "start": "unused", "end": moment}, "expected": HISTORY[LOGS][moment]}
        for days, moment in ((1, "2026-10-29T12:00:00Z"), (7, "2026-10-23T12:00:00Z"))
    ]
    return metrics + logs


def queries_for(checked):
    """The queries that fit a backup with these apps, or None when no history applies."""
    kinds = [kind for kind, slug in (("metrics", METRICS), ("logs", LOGS)) if slug in checked]
    return [query for query in history_queries() if query["kind"] in kinds] or None


def add(tar, name, value):
    info = tarfile.TarInfo(name)
    info.size = len(value)
    tar.addfile(info, io.BytesIO(value))


def backup(path, *, checked=(), others=OTHERS, media=MEDIA, core="2026.12.3", history=HISTORY, mode="partial",
           backup_id="example1", unstored=(), unlisted=(), corrupt=(), stopped=(), edit=lambda metadata: None):
    """Write a backup laid out the way Supervisor writes one.

    unstored: listed in backup.json, but its data is missing.
    unlisted: data present, but not listed. Supervisor leaves this when saving an app fails.
    stopped: not running when it was backed up, so Supervisor does not start it.
    """
    apps = {**others, **{slug: "1.0.0" for slug in checked}}
    with path.open("wb") as output, SecureTarArchive(fileobj=output, mode="w", password=PASSWORD, create_version=3) as outer:
        for slug, version in apps.items():
            if slug in unstored:
                continue
            if slug in corrupt:
                add(outer.tar, f"./{slug}.tar.gz", b"not an encrypted archive")
                continue
            with outer.create_tar(f"./{slug}.tar.gz") as inner:
                add(inner, "./addon.json", json.dumps({"version": version, "state": "stopped" if slug in stopped else "started"}).encode())
                add(inner, "data/history.json", json.dumps(history.get(slug, {})).encode())
        with outer.create_tar("./homeassistant.tar.gz") as inner:
            add(inner, "./homeassistant.json", b"{}")
            add(inner, "data/configuration.yaml", b"synthetic")
        with outer.create_tar("./supervisor.tar.gz") as inner:
            add(inner, "mounts.json", b"{}")
        for folder in ("share", "ssl"):
            if folder in unstored:
                continue
            with outer.create_tar(f"./{folder}.tar.gz") as inner:
                add(inner, "./other.txt", b"synthetic")
                for name, content in media.items() if folder == "share" else ():
                    add(inner, f"./paperless/media/{name}", content)
        metadata = {
            "slug": backup_id, "name": "Synthetic", "type": mode, "date": "2026-12-24T12:45:00+00:00",
            "homeassistant": {"version": core}, "folders": ["share", "ssl"],
            "addons": [{"slug": slug, "name": slug, "version": version} for slug, version in apps.items() if slug not in unlisted],
        }
        edit(metadata)
        add(outer.tar, "./backup.json", json.dumps(metadata).encode())
    return path


class Lab:
    """A locked, isolated lab as verify_native_restore.py sees it from the outside."""

    def __init__(self, root):
        self.root = root
        self.lab, self.guest, self.host_bin = root / "lab", root / "guest", root / "bin"
        self.lab.mkdir()
        (self.lab / "state.json").write_text(json.dumps({"restore_locked": True, "last_network": "isolated"}))
        (self.lab / "qemu.pid").write_text("1\n")
        for name, secret in (("key", PASSWORD), ("token", "synthetic-ha-token"), ("ssh-key", "unused")):
            (root / name).write_text(secret + "\n")
            (root / name).chmod(0o600)
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(str(self.lab / "qmp.sock"))
        self.server.listen()
        threading.Thread(target=self.serve_qmp, daemon=True).start()

    def serve_qmp(self):
        while True:
            try:
                connection, _ = self.server.accept()
            except OSError:
                return
            with connection, connection.makefile("rwb", buffering=0) as stream:
                stream.write(b'{"QMP":{}}\n')
                stream.readline()
                stream.write(b'{"return":{}}\n')
                stream.readline()
                stream.write(b'{"return":{"status":"running"}}\n')

    def backup(self, name="backup.tar", **options):
        return backup(self.root / name, **options)

    def restore(self, archive, *, queries=None, installed=None, faults=None, timeout=60, key="key"):
        """Run the command. queries=None leaves --expectations out."""
        fake.install(self.host_bin, self.guest, installed, faults)
        report = self.root / "report.json"
        options = {"lab-dir": self.lab, "archive": archive, "key-file": self.root / key, "ha-token-file": self.root / "token",
                   "ssh-key": self.root / "ssh-key", "report": report, "timeout": timeout}
        if queries is not None:
            options["expectations"] = self.root / "expectations.json"
            options["expectations"].write_text(json.dumps({"schema_version": 1, "queries": queries}))
        # Only the waiting between polls is shortened. The process is otherwise the shipped command.
        quick = "import runpy,sys,time; wait=time.sleep; time.sleep=lambda s: wait(min(s,.05)); sys.argv=sys.argv[1:]; runpy.run_path(sys.argv[0], run_name='__main__')"
        arguments = [text for name, value in options.items() for text in (f"--{name}", str(value))]
        done = subprocess.run([sys.executable, "-c", quick, str(VERIFIER), "restore", *arguments], capture_output=True, text=True, timeout=120,
                              env={**os.environ, "PATH": f"{self.host_bin}:{os.environ['PATH']}", "FAKE_GUEST": str(self.guest), "FAKE_LAB": str(self.lab.resolve())})
        log = self.guest / "commands.log"
        return Outcome(done, json.loads(report.read_text()) if report.exists() else None, log.read_text() if log.exists() else "")


class Outcome:
    def __init__(self, done, report, commands):
        self.code, self.stdout, self.stderr = done.returncode, done.stdout, done.stderr
        self.report, self.commands = report, commands

    def passed(self):
        assert (self.code, self.stderr) == (0, ""), (self.stderr, self.report)
        assert self.report["status"] == "passed"
        assert self.report["paperless"]["matches"] is True
        assert self.report["paperless"]["file_count"] == len(MEDIA)
        assert self.report["core"]["version"] == "2026.12.3"
        return self.report

    def failed(self, reason, phase=None):
        assert self.code == 1, self.stdout
        assert self.report["status"] == "failed"
        assert reason in self.report["failure"]
        assert self.stderr.strip() == self.report["failure"]
        assert "passed" not in self.stdout
        if phase:
            assert self.report["phase"] == phase
        return self.report

    def rejected_before_guest(self, reason):
        self.failed(reason)
        assert self.commands == ""


@pytest.fixture
def lab():
    # A short path: the QMP socket name has a length limit.
    with tempfile.TemporaryDirectory(prefix="nr-") as directory:
        value = Lab(Path(directory))
        yield value
        value.server.close()


# Which checks apply

def test_modern_backup_needs_no_expectations(lab):
    outcome = lab.restore(lab.backup())
    report = outcome.passed()
    assert report["app_checks"] == {slug: "not_in_backup" for slug in CHECKED}
    assert report["historical_queries"] == []
    assert report["installed_apps"] == {slug: {"version": version, "state": "started"} for slug, version in OTHERS.items()}
    assert outcome.stdout.splitlines()[-1] == NOT_CHECKED + ", ".join(CHECKED)
    for text in ("8428", "9428", "ha apps info"):
        assert text not in outcome.commands


INVENTORIES = [apps for size in range(4) for apps in itertools.combinations(CHECKED, size)]


@pytest.mark.parametrize("checked", INVENTORIES, ids=lambda apps: "+".join(slug.split("_")[1] for slug in apps) or "none")
def test_every_inventory_gets_exactly_its_own_checks(lab, checked):
    outcome = lab.restore(lab.backup(checked=checked), queries=queries_for(checked))
    report = outcome.passed()
    assert report["app_checks"] == {slug: "checked" if slug in checked else "not_in_backup" for slug in CHECKED}
    assert {slug: app["state"] for slug, app in report["apps"].items()} == {slug: "started" for slug in checked}
    compared = [(item["kind"], item["days_ago"], item["actual"], item["matches"]) for item in report["historical_queries"]]
    assert compared == [(query["kind"], query["days_ago"], query["expected"], True) for query in queries_for(checked) or []]
    absent = [slug for slug in CHECKED if slug not in checked]
    assert (outcome.stdout.splitlines()[-1] == NOT_CHECKED + ", ".join(absent)) is bool(absent)


def test_empty_thirty_day_baseline_is_still_skipped(lab):
    queries = history_queries()
    queries[2].update(expected=None, skipped=True)
    report = lab.restore(lab.backup(checked=CHECKED), queries=queries).passed()
    assert [item["matches"] for item in report["historical_queries"]] == [True, True, None, True, True]


def test_full_backup(lab):
    outcome = lab.restore(lab.backup(checked=CHECKED, mode="full"), queries=history_queries())
    outcome.passed()
    assert "--homeassistant" not in outcome.commands


# Rejected before anything reaches the guest

@pytest.mark.parametrize("checked, named", [((METRICS,), METRICS), ((LOGS, PAPERLESS), LOGS), (CHECKED, f"{METRICS}, {LOGS}")])
def test_history_in_backup_requires_expectations(lab, checked, named):
    lab.restore(lab.backup(checked=checked)).rejected_before_guest(f"--expectations is required, because this backup contains {named}")


def test_paperless_app_alone_requires_no_expectations(lab):
    report = lab.restore(lab.backup(checked=(PAPERLESS,))).passed()
    assert report["apps"][PAPERLESS]["state"] == "started"


@pytest.mark.parametrize("app", [*CHECKED, "core_mosquitto", "share"])
def test_listed_but_missing_component(lab, app):
    archive = lab.backup(checked=CHECKED, unstored=(app,))
    lab.restore(archive, queries=history_queries()).rejected_before_guest("Declared or required backup component missing")


@pytest.mark.parametrize("app", [*CHECKED, "core_mosquitto"])
def test_failed_app_save_does_not_count_as_absent(lab, app):
    archive = lab.backup(checked=CHECKED, unlisted=(app,))
    lab.restore(archive, queries=history_queries()).rejected_before_guest(f"Backup holds data it does not list, so saving it failed: {app}")


def test_unlisted_folder(lab):
    archive = lab.backup(edit=lambda metadata: metadata["folders"].remove("ssl"))
    lab.restore(archive).rejected_before_guest("Backup holds data it does not list, so saving it failed: ssl")


@pytest.mark.parametrize("app", CHECKED)
def test_corrupt_app(lab, app):
    archive = lab.backup(checked=CHECKED, corrupt=(app,))
    lab.restore(archive, queries=history_queries()).rejected_before_guest("Cannot read or decrypt backup archive")


@pytest.mark.parametrize("keep, reason", [
    (lambda data: data[:data.rindex(b"}") + 1].ljust(-(-(data.rindex(b"}") + 1) // 512) * 512, b"\0"), "Incomplete outer archive"),
    (lambda data: data[:len(data) // 2], "Archive backup metadata is missing or invalid"),
    (lambda data: data[:700], "Archive backup metadata is missing or invalid"),
], ids=["no end marker", "half", "first header"])
def test_truncated_backup(lab, keep, reason):
    archive = lab.backup()
    archive.write_bytes(keep(archive.read_bytes()))
    lab.restore(archive).rejected_before_guest(reason)


def test_wrong_key(lab):
    lab.restore(lab.backup(), key="token").rejected_before_guest("Cannot read or decrypt backup archive")


def test_backup_without_media(lab):
    lab.restore(lab.backup(media={})).rejected_before_guest("Paperless media is missing or empty")


def test_app_without_version(lab):
    archive = lab.backup(edit=lambda metadata: metadata["addons"][0].pop("version"))
    lab.restore(archive).rejected_before_guest("Backup does not state the version of every app")


@pytest.mark.parametrize("change, reason", [
    (lambda queries: queries.pop(0), "Historical expectations are incomplete"),
    (lambda queries: queries.pop(), "Historical expectations are incomplete"),
    (lambda queries: queries.append(queries[0]), "Historical expectations are incomplete"),
    (lambda queries: queries[4].update(days_ago=2), "Historical expectations are incomplete"),
    (lambda queries: queries[0].update(skipped=True), "A required historical query cannot be skipped"),
    (lambda queries: queries[0].pop("skipped"), "Invalid historical query"),
    (lambda queries: queries[0].update(path="/select/logsql/query"), "Invalid historical query"),
    (lambda queries: queries[0].update(expected="0"), "Historical expectation is empty"),
    (lambda queries: queries[3].update(expected=None), "Historical expectation is empty"),
], ids=["no metrics day 1", "no logs day 7", "duplicate", "unknown day", "skipped", "no skipped", "path", "zero", "none"])
def test_bad_expectations(lab, change, reason):
    queries = history_queries()
    change(queries)
    lab.restore(lab.backup(checked=CHECKED), queries=queries).rejected_before_guest(reason)


@pytest.mark.parametrize("checked, named", [((), f"{METRICS}, {LOGS}"), ((METRICS, PAPERLESS), LOGS), ((LOGS,), METRICS)])
def test_expected_history_that_the_backup_lacks(lab, checked, named):
    """An app whose pre-backup command failed leaves neither data nor a listing."""
    outcome = lab.restore(lab.backup(checked=checked), queries=history_queries())
    outcome.rejected_before_guest(f"Expectations cover an app this backup does not contain: {named}. ")


def test_validate_command_names_the_reason(lab):
    archive = lab.backup(checked=CHECKED, unstored=(LOGS,))
    done = subprocess.run([sys.executable, str(VERIFIER), "validate", "--archive", str(archive), "--key-file", str(lab.root / "key"), "--backup-id", "example1"], capture_output=True, text=True, timeout=60)
    assert (done.returncode, done.stderr) == (1, "Declared or required backup component missing\n")


# The guest reports success but holds something else

def wrong_restore(lab, checked=(), timeout=60, **other):
    """Restore one backup while the guest unpacks another one. Returns the outcome."""
    substitute = lab.backup("other.tar", **{"checked": checked, **other})
    return lab.restore(lab.backup(checked=checked), queries=queries_for(checked), faults={"restores_instead": str(substitute)}, timeout=timeout)


@pytest.mark.parametrize("checked", [(), CHECKED], ids=["modern", "historical"])
@pytest.mark.parametrize("media, reason", [
    ({**MEDIA, "documents/b.pdf": b"SECOND document"}, "same number of files but different names or contents"),
    ({"documents/a.pdf": MEDIA["documents/a.pdf"], "documents/c.pdf": MEDIA["documents/b.pdf"]}, "same number of files but different names or contents"),
    ({"documents/a.pdf": MEDIA["documents/b.pdf"], "documents/b.pdf": MEDIA["documents/a.pdf"]}, "same number of files but different names or contents"),
    ({"documents/a.pdf": MEDIA["documents/a.pdf"]}, "different number of files"),
    ({**MEDIA, "documents/c.pdf": b"extra"}, "different number of files"),
    ({}, "Paperless media folder is missing"),
], ids=["changed", "renamed", "swapped", "fewer", "more", "none"])
def test_wrong_media(lab, checked, media, reason):
    report = wrong_restore(lab, checked, media=media).failed(reason, "paperless_inventory")
    if media:
        assert report["paperless"]["file_count"] == len(media)
        assert report["paperless"]["matches"] is False


@pytest.mark.parametrize("checked", [(), CHECKED], ids=["modern", "historical"])
def test_wrong_core_version(lab, checked):
    wrong_restore(lab, checked, core="2026.12.2", timeout=4).failed("Core API is not running the backed-up version", "restore")


@pytest.mark.parametrize("checked", [(), CHECKED], ids=["modern", "historical"])
def test_app_missing_after_restore(lab, checked):
    wrong_restore(lab, checked, others={"core_mosquitto": "7.1.0"}).failed("Restored guest lacks apps the backup lists: abcdef01_example", "app_inventory")


@pytest.mark.parametrize("checked", [(), CHECKED], ids=["modern", "historical"])
def test_same_number_of_apps_but_another_one(lab, checked):
    others = {"core_mosquitto": "7.1.0", "abcdef01_different": "2.0.0"}
    wrong_restore(lab, checked, others=others).failed("Restored guest lacks apps the backup lists: abcdef01_example", "app_inventory")


@pytest.mark.parametrize("checked", [(), CHECKED], ids=["modern", "historical"])
def test_same_apps_but_another_version(lab, checked):
    wrong_restore(lab, checked, others={**OTHERS, "core_mosquitto": "7.0.0"}).failed("Restored guest has other versions of: core_mosquitto", "app_inventory")


@pytest.mark.parametrize("app", CHECKED)
def test_guest_has_an_app_the_backup_lacks(lab, app):
    """The archive says absent, so the check was dropped. The guest must agree."""
    wrong_restore(lab, others=OTHERS | {app: "1.0.0"}).failed(f"Guest has an app this backup does not contain: {app}", "app_inventory")


@pytest.mark.parametrize("app", CHECKED)
def test_checked_app_missing_after_restore(lab, app):
    substitute = lab.backup("other.tar", checked=[slug for slug in CHECKED if slug != app])
    outcome = lab.restore(lab.backup(checked=CHECKED), queries=history_queries(), faults={"restores_instead": str(substitute)}, timeout=4)
    outcome.failed(f"Backed-up app is not installed: {app}", "restore")


@pytest.mark.parametrize("app", CHECKED)
def test_checked_app_does_not_start(lab, app):
    outcome = lab.restore(lab.backup(checked=CHECKED), queries=history_queries(), faults={"state": {app: "error"}}, timeout=4)
    outcome.failed(f"Backed-up app is not started: {app}", "restore")


def test_app_stopped_before_the_backup_stays_stopped(lab):
    report = lab.restore(lab.backup(stopped=("core_mosquitto",))).passed()
    assert report["installed_apps"]["core_mosquitto"] == {"version": "7.1.0", "state": "stopped"}


@pytest.mark.parametrize("checked, app, moment", [
    (CHECKED, METRICS, "3000"), (CHECKED, LOGS, "2026-10-23T12:00:00Z"), ((METRICS,), METRICS, "1000"), ((LOGS,), LOGS, "2026-10-29T12:00:00Z"),
])
@pytest.mark.parametrize("count", ["1", None])
def test_wrong_history(lab, checked, app, moment, count):
    history = {**HISTORY, app: {**HISTORY[app], moment: count}}
    report = wrong_restore(lab, checked, history=history).failed("Restored historical data did not match the baseline", "historical_queries")
    assert [item["matches"] for item in report["historical_queries"]].count(False) == 1


# The restore itself goes wrong

@pytest.mark.parametrize("fault, reason", [("error", "Home Assistant restore command reported an error"), ("exit", "Home Assistant restore command failed")])
def test_restore_command_fails(lab, fault, reason):
    lab.restore(lab.backup(), faults={"cli": fault}).failed(reason, "restore")


def test_timeout_names_the_last_problem(lab):
    lab.restore(lab.backup(), faults={"cli": "slow"}, timeout=1).failed("Last problem: The restore command has not finished", "restore")


def test_guest_can_reach_the_network(lab):
    outcome = lab.restore(lab.backup(), faults={"network": True})
    outcome.failed("Lab isolation probe failed", "isolation_before_upload")
    assert "backups" not in outcome.commands


def test_lab_already_holds_an_app_the_backup_lacks(lab):
    """A partial restore leaves other apps in place, so stop before the long upload."""
    outcome = lab.restore(lab.backup(), installed={LOGS: {"version": "1.0.0", "state": "started"}})
    outcome.failed(f"Guest has an app this backup does not contain: {LOGS}", "stage_archive")
    assert "ha backups restore" not in outcome.commands


def test_full_restore_replaces_what_the_lab_held(lab):
    outcome = lab.restore(lab.backup(mode="full"), installed={LOGS: {"version": "1.0.0", "state": "started"}})
    outcome.passed()
