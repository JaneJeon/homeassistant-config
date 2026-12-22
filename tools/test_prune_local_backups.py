"""Checks for scripts/prune_local_backups.py, against a fake Supervisor."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "prune_local_backups.py"
sys.path.insert(0, str(SCRIPT.parent))

import prune_local_backups as prune  # noqa: E402

NOW = datetime(2026, 12, 22, 17, 0, tzinfo=timezone.utc)


def backup(slug, locations, minutes_old, name=None):
    return {
        "slug": slug,
        "name": name or slug,
        "date": (NOW - timedelta(minutes=minutes_old)).isoformat(),
        "locations": locations,
    }


def slugs(decided):
    return [slug for slug, _ in decided["delete"]]


class Plan(unittest.TestCase):
    def test_deletes_old_local_copies_only(self):
        decided = prune.plan(
            [
                backup("app_update", [None], 90),
                backup("named_local", [".local"], 90),
                backup("b2_temp", [".cloud_backup"], 90),
                backup("share", ["nas"], 90),
                backup("local_and_share", [None, "nas"], 90),
                backup("fresh", [None], 5),
            ],
            [],
            NOW,
        )
        self.assertEqual(slugs(decided), ["app_update", "named_local", "local_and_share"])
        self.assertEqual(decided["kept"], ["fresh (fresh)"])
        self.assertIsNone(decided["skipped"])

    def test_waits_while_an_update_or_backup_runs(self):
        for name in ("app_manager_update", "addon_manager_update",
                     "backup_manager_partial_backup", "backup_manager_full_restore"):
            decided = prune.plan([backup("old", [None], 90)],
                                 [{"name": name, "done": False, "child_jobs": []}], NOW)
            self.assertEqual(slugs(decided), [], name)
            self.assertIn(name, decided["skipped"])

    def test_finds_a_running_child_job(self):
        jobs = [{"name": "mount_manager_reload", "done": False, "child_jobs": [
            {"name": "backup_manager_full_backup", "done": False, "child_jobs": []}]}]
        self.assertEqual(slugs(prune.plan([backup("old", [None], 90)], jobs, NOW)), [])

    def test_ignores_finished_and_unrelated_jobs(self):
        jobs = [
            {"name": "app_manager_update", "done": True, "child_jobs": []},
            {"name": "mount_manager_reload", "done": False, "child_jobs": []},
        ]
        self.assertEqual(slugs(prune.plan([backup("old", [None], 90)], jobs, NOW)), ["old"])

    def test_date_without_time_zone_is_utc(self):
        b = backup("old", [None], 90)
        b["date"] = (NOW - timedelta(minutes=90)).replace(tzinfo=None).isoformat()
        self.assertEqual(slugs(prune.plan([b], [], NOW)), ["old"])


class FakeSupervisor(BaseHTTPRequestHandler):
    backups: list = []
    jobs: list = []
    deletes: list = []
    fail_delete = False

    def log_message(self, *args):
        pass

    def reply(self, data, result="ok"):
        body = json.dumps({"result": result, "data": data, "message": "no"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        assert self.headers["Authorization"] == "Bearer test-token"
        if self.path == "/backups":
            self.reply({"backups": self.backups})
        elif self.path == "/jobs/info":
            self.reply({"jobs": self.jobs, "ignore_conditions": []})
        else:
            self.send_error(404)

    def do_DELETE(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeSupervisor.deletes.append((self.path, body))
        self.reply({}, "error" if self.fail_delete else "ok")


class EndToEnd(unittest.TestCase):
    def setUp(self):
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        FakeSupervisor.backups = [
            {"slug": "aaa", "name": "WittCam 1.2.0", "date": old, "locations": [None]},
            {"slug": "bbb", "name": "Automatic backup", "date": old, "locations": [".cloud_backup"]},
        ]
        FakeSupervisor.jobs = []
        FakeSupervisor.deletes = []
        FakeSupervisor.fail_delete = False
        self.server = HTTPServer(("127.0.0.1", 0), FakeSupervisor)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def run_script(self):
        env = dict(os.environ, SUPERVISOR_TOKEN="test-token",
                   SUPERVISOR_URL=f"http://127.0.0.1:{self.server.server_port}")
        done = subprocess.run([sys.executable, str(SCRIPT)], env=env,
                              capture_output=True, text=True, timeout=30)
        return done.returncode, json.loads(done.stdout)

    def test_deletes_only_the_local_copy(self):
        code, out = self.run_script()
        self.assertEqual(code, 0)
        self.assertEqual(FakeSupervisor.deletes, [("/backups/aaa", {"location": [".local"]})])
        self.assertEqual(out["deleted"], ["WittCam 1.2.0 (aaa)"])

    def test_nothing_deleted_during_an_update(self):
        FakeSupervisor.jobs = [{"name": "app_manager_update", "done": False, "child_jobs": []}]
        code, out = self.run_script()
        self.assertEqual((code, FakeSupervisor.deletes), (0, []))
        self.assertIn("app_manager_update", out["skipped"])

    def test_failed_delete_exits_1(self):
        FakeSupervisor.fail_delete = True
        code, out = self.run_script()
        self.assertEqual(code, 1)
        self.assertIn("aaa", out["error"])


if __name__ == "__main__":
    unittest.main()
