"""Time Home Assistant's automatic backups, stage by stage, from its own events.

A stage lasts from the event that names it to the next event. This says where a
backup spent its time. It never says that a backup is complete or readable.
"""

from __future__ import annotations

import time

from homeassistant.components.backup import (
    CreateBackupEvent,
    CreateBackupStage,
    CreateBackupState,
)
from homeassistant.core import callback
from homeassistant.util import dt as dt_util

# The time between the start of a backup and the first stage Home Assistant names.
STARTING = "starting"

LABELS = {
    STARTING: "Starting",
    "addon_repositories": "App repositories and preparation",
    "home_assistant": "Home Assistant",
    "addons": "Apps",
    "folders": "Folders",
    "finishing_file": "Finishing the file",
    "await_addon_restarts": "Waiting for apps to restart",
    "upload_to_agents": "Upload",
    "cleaning_up": "Deleting old backups",
    "open_download": "Finding the backup and opening the download",
    "wait_for_data": "Waiting for B2 data",
    "decrypt_and_check": "Decrypting and checking (can overlap the download)",
}


class RunRecorder:
    """Keep the current and the last automatic backup in the stored data."""

    def __init__(self, manager, data: dict, clock=time.monotonic) -> None:
        self.manager = manager
        self.data = data
        # Wall time can be corrected while a backup runs, so it never measures one.
        self.clock = clock
        self.stage_began: float | None = None
        self.known_before_upload: dict[str, dict] | None = None
        self.last_attempt = self._automatic_attempt()
        self._interrupt()

    def _automatic_attempt(self):
        return getattr(self.manager.config.data, "last_attempted_automatic_backup", None)

    def _interrupt(self) -> bool:
        """Set aside a run whose end was never seen, without guessing its duration."""
        run = self.data.pop("current_run", None)
        if run is None:
            return False
        self.data["last_run"] = run | {"outcome": "interrupted"}
        return True

    @callback
    def observe(self, event) -> bool:
        """Follow one backup manager event. Return whether the stored data changed."""
        # Upload progress events also carry the create_backup manager state, but no stage.
        if not isinstance(event, CreateBackupEvent):
            return False
        if event.state == CreateBackupState.IN_PROGRESS and event.stage is None:
            return self._start()
        run = self.data.get("current_run")
        if run is None:
            return False
        if event.state == CreateBackupState.IN_PROGRESS:
            return self._enter(run, event.stage)
        self._close_stage(run)
        run["outcome"] = "completed" if event.state == CreateBackupState.COMPLETED else "failed"
        run["ended_at"] = dt_util.utcnow().isoformat()
        self.data["last_run"] = self.data.pop("current_run")
        return True

    def _start(self) -> bool:
        changed = self._interrupt()
        # Events do not say which kind of backup runs. Home Assistant sets this time
        # right before the first event of an automatic backup, and at no other point.
        attempt = self._automatic_attempt()
        automatic = attempt != self.last_attempt
        self.last_attempt = attempt
        if not automatic:
            return changed
        now = dt_util.utcnow().isoformat()
        self.stage_began = self.clock()
        self.known_before_upload = None
        self.data["current_run"] = {
            "started_at": now, "ended_at": None, "outcome": "running", "backup_id": None,
            "failed_agents": None, "stage": STARTING, "stage_started_at": now, "stages": {},
        }
        return True

    def _enter(self, run: dict, stage: CreateBackupStage) -> bool:
        # Supervisor names the last stage again when its job ends.
        if stage == run["stage"]:
            return False
        # Home Assistant also asks for the job's stage once, right after the backup starts.
        # A slow answer can name a stage that is already over. Supervisor never goes back
        # to a stage, and app repositories are always first.
        if stage in run["stages"] or (
            stage == CreateBackupStage.ADDON_REPOSITORIES and run["stage"] != STARTING
        ):
            return False
        self._close_stage(run)
        if stage == CreateBackupStage.UPLOAD_TO_AGENTS:
            self.known_before_upload = self._known_backups()
        elif stage == CreateBackupStage.CLEANING_UP:
            if uploaded := self._uploaded_backup():
                run["backup_id"] = uploaded["backup_id"]
                run["failed_agents"] = uploaded["failed_agent_ids"]
        run["stage"] = str(stage)
        run["stage_started_at"] = dt_util.utcnow().isoformat()
        return True

    def _close_stage(self, run: dict) -> None:
        now = self.clock()
        run["stages"][run["stage"]] = now - self.stage_began
        self.stage_began = now

    def _known_backups(self) -> dict[str, dict] | None:
        try:
            return {item["backup_id"]: item for item in self.manager.known_backups.to_list()}
        except Exception:
            return None  # This is not a public interface. Without it, the run has no ID.

    def _uploaded_backup(self) -> dict | None:
        """Return the manager's entry for the backup of this run, or None if in doubt.

        Events carry no backup ID. The manager runs one job at a time, and adds the
        backup to its own list right before it sends the cleaning_up event, so the one
        new entry is this run's backup. The agents' listings can't show this: a backup
        made directly in Supervisor appears there too, and a failed upload doesn't.
        """
        known = self._known_backups()
        if known is None or self.known_before_upload is None:
            return None
        new = known.keys() - self.known_before_upload.keys()
        return known[new.pop()] if len(new) == 1 else None


def failed_stage(run: dict) -> str | None:
    """Say where a backup failed, as exactly as the events allow."""
    if run["outcome"] != "failed":
        return None
    # Home Assistant still deletes old backups after a failed upload, and only then
    # reports the failure. A failed deletion does not fail the backup.
    if run["stage"] in ("upload_to_agents", "cleaning_up"):
        return label("upload_to_agents")
    # Supervisor has steps that Home Assistant does not know and sends no event for.
    return f"{label(run['stage'])}, or a step after it that Home Assistant did not name"


def label(stage: str) -> str:
    return LABELS.get(stage, stage.replace("_", " ").capitalize())


def duration(seconds: float) -> str:
    minutes, rest = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours} h {minutes} min"
    return f"{minutes} min {rest} s" if minutes else f"{rest} s"


def describe(stages: dict[str, float], unfinished: str | None = None) -> tuple[str | None, dict]:
    """Return the slowest stage, and sensor attributes with the time of every stage."""
    total = sum(stages.values())
    lines = {stage: f"{label(stage)}: {duration(seconds)}" for stage, seconds in stages.items()}
    slowest = None
    if unfinished:
        # The unfinished stage may have been the slowest one, so nothing is ranked.
        lines[unfinished] = f"{label(unfinished)}: not known, the end was not seen"
    elif total > 0:
        lines = {stage: f"{line} ({stages[stage] / total:.0%})" for stage, line in lines.items()}
        slowest = lines[max(stages, key=stages.get)]
    return slowest, {
        "stages": list(lines.values()),
        "stage_seconds": {stage: round(seconds, 1) for stage, seconds in stages.items()},
    }
