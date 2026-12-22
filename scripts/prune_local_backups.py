"""Delete backups that sit on the Green's own disk, once nothing needs them.

Run by the automation in packages/local_backup_cleanup.yaml, inside the Home
Assistant container, which has SUPERVISOR_TOKEN.

App updates leave a backup of the app on the Green's own disk (Supervisor's
"local" location): Supervisor's auto update always asks for one, and an update
by hand makes one when "Keep backup of the last version" is on. Once the update
is done that copy is not needed. The way back is the daily Backblaze backup.

What it deletes: the local copy of every backup that has one and is at least
MIN_AGE old. It asks Supervisor to remove only the ".local" location, so a copy
anywhere else stays. Backblaze copies are not Supervisor locations at all; Home
Assistant uploads them itself, so this can't reach them.

When it deletes nothing: while Supervisor runs a backup, restore or update job.

Prints one JSON line: {"deleted": [...], "kept": [...], "skipped": reason}.
Exits 1 if Supervisor can't be read or a delete fails.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

SUPERVISOR = os.environ.get("SUPERVISOR_URL", "http://supervisor")
MIN_AGE = timedelta(minutes=30)
BUSY_JOB = re.compile(r"backup|restore|update")


def busy_jobs(jobs: list[dict]) -> list[str]:
    """Names of unfinished backup, restore or update jobs, children included."""
    found = []
    stack = list(jobs)
    while stack:
        job = stack.pop()
        if not job.get("done") and BUSY_JOB.search(job.get("name") or ""):
            found.append(job["name"])
        stack.extend(job.get("child_jobs") or [])
    return found


def is_local(location: str | None) -> bool:
    return location in (None, "", ".local")


def plan(backups: list[dict], jobs: list[dict], now: datetime) -> dict:
    """Decide which local copies to delete. Pure, so it can be tested."""
    busy = busy_jobs(jobs)
    if busy:
        return {"delete": [], "kept": [], "skipped": "busy: " + ", ".join(busy)}
    delete, kept = [], []
    for b in backups:
        if not any(is_local(loc) for loc in b.get("locations") or []):
            continue
        made = datetime.fromisoformat(b["date"])
        if made.tzinfo is None:
            made = made.replace(tzinfo=timezone.utc)
        age = now - made
        label = f'{b.get("name") or b["slug"]} ({b["slug"]})'
        (delete if age >= MIN_AGE else kept).append((b["slug"], label))
    return {"delete": delete, "kept": [label for _, label in kept], "skipped": None}


def call(method: str, path: str, body: dict | None = None) -> dict:
    request = urllib.request.Request(
        SUPERVISOR + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Authorization": "Bearer " + os.environ["SUPERVISOR_TOKEN"],
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        answer = json.load(response)
    if answer.get("result") != "ok":
        raise RuntimeError(f"{method} {path}: {answer.get('message')}")
    return answer.get("data") or {}


def main() -> int:
    try:
        backups = call("GET", "/backups")["backups"]
        jobs = call("GET", "/jobs/info")["jobs"]
    except Exception as err:  # noqa: BLE001
        print(json.dumps({"error": f"reading Supervisor: {err}"}))
        return 1
    decided = plan(backups, jobs, datetime.now(timezone.utc))
    deleted, failed = [], []
    for slug, label in decided["delete"]:
        try:
            call("DELETE", f"/backups/{slug}", {"location": [".local"]})
            deleted.append(label)
        except Exception as err:  # noqa: BLE001
            failed.append(f"{label}: {err}")
    result = {
        "deleted": deleted,
        "kept": decided["kept"],
        "skipped": decided["skipped"],
    }
    if failed:
        result["error"] = "; ".join(failed)
    print(json.dumps(result))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
