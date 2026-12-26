"""Archive validation and actual restoration are separate observations."""

from datetime import timedelta

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import UnitOfTime
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util import dt as dt_util

from . import DOMAIN, SIGNAL
from .timing import describe, failed_stage, label

LIMITS = {
    "open_download": "Finding the backup and opening the download",
    "download": "Download from B2",
    "decrypt_and_check": "Decrypting and checking",
}
OVERDUE = timedelta(hours=36)  # The same limit as the stale backup alert in automations.yaml


async def async_setup_platform(hass, config, async_add_entities, discovery_info=None):
    checks = hass.data[DOMAIN]
    async_add_entities([NativeBackupSensor(checks, key, name) for key, name in (
        ("status", "Native snapshot backup status"),
        ("last_validated", "Native snapshot backup last validated"),
        ("restore_test", "Native snapshot backup last restore test"),
    )] + [
        BackupDurationSensor(checks, "duration", "Native snapshot backup duration"),
        CheckDurationSensor(checks, "check_duration", "Native snapshot backup check duration"),
        LastAttemptSensor(checks, "last_attempt", "Native snapshot backup last attempt"),
    ])


class NativeBackupSensor(SensorEntity):
    _attr_should_poll = False

    def __init__(self, checks, key, name):
        self.checks = checks
        self.key = key
        self._attr_name = name
        self._attr_unique_id = f"{DOMAIN}_{key}"
        if key != "status":
            self._attr_device_class = SensorDeviceClass.TIMESTAMP

    async def async_added_to_hass(self):
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL, self.async_write_ha_state))

    @property
    def native_value(self):
        if self.key == "status":
            if self.checks.data.get("scan_error"):
                return "unavailable"
            pending = self.checks.data.get("pending")
            if pending and not self.checks.checking_id:
                latest = self.checks.data.get("latest_created_at")
                if not latest or dt_util.parse_datetime(pending["created_at"]) >= dt_util.parse_datetime(latest):
                    return "unverified"
            return "checking" if self.checks.checking_id else self.checks.data.get("status", "unverified")
        value = self.checks.data.get(self.key)
        if self.key == "restore_test":
            value = (value or {}).get("tested_at")
        return dt_util.parse_datetime(value) if value else None

    @property
    def extra_state_attributes(self):
        data = self.checks.data
        if self.key == "restore_test":
            return data.get("restore_test", {})
        if self.key == "last_validated":
            return {"backup_id": data.get("last_validated_id")}
        return {k: data.get(k) for k in ("latest_backup_id", "latest_created_at", "last_error", "scan_error")} | {"checking_backup_id": self.checks.checking_id}


class DurationSensor(NativeBackupSensor):
    """A duration in seconds, known only for something that ran to its end."""

    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_suggested_unit_of_measurement = UnitOfTime.MINUTES
    _attr_suggested_display_precision = 0
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, checks, key, name):
        super().__init__(checks, key, name)
        self._attr_device_class = SensorDeviceClass.DURATION


class BackupDurationSensor(DurationSensor):
    """The last automatic backup, as Home Assistant's backup events showed it."""

    @property
    def native_value(self):
        run = self.checks.data.get("last_run")
        # Home Assistant also reports success when an agent, such as B2, was not available.
        if not run or run["outcome"] != "completed" or run["failed_agents"]:
            return None
        return round(sum(run["stages"].values()), 1)

    @property
    def extra_state_attributes(self):
        run, current = self.checks.data.get("last_run"), self.checks.data.get("current_run")
        attributes = {"running": current and {
            "started_at": current["started_at"], "stage": label(current["stage"]),
            "stage_started_at": current["stage_started_at"],
        }}
        if not run:
            return attributes
        slowest, stages = describe(run["stages"], run["stage"] if run["outcome"] == "interrupted" else None)
        return {
            "outcome": run["outcome"], "slowest_stage": slowest, **stages, "failed_stage": failed_stage(run),
            "not_stored_in": run["failed_agents"], **{k: run[k] for k in ("backup_id", "started_at", "ended_at")},
        } | attributes


class CheckDurationSensor(DurationSensor):
    """The last content check of the newest checked backup, whose ID is known."""

    @property
    def report(self):
        return self.checks.data["attempts"].get(self.checks.data.get("latest_backup_id"), {})

    @property
    def native_value(self):
        if self.report.get("status") != "valid" or "timing" not in self.report:
            return None
        return round(sum(self.report["timing"]["stages"].values()), 1)

    @property
    def extra_state_attributes(self):
        timing = self.report.get("timing")
        if not timing:
            return {}
        valid = self.report["status"] == "valid"
        return {
            "outcome": self.report["status"], "limited_by": LIMITS[timing["limited_by"]] if valid else None,
            **describe(timing["stages"])[1], "attempt": timing["attempt"],
            "backup_id": self.report["backup_id"], "started_at": timing["started_at"],
        }


class LastAttemptSensor(NativeBackupSensor):
    """Whether the last automatic backup can be trusted, in words.

    It matches the backup to its own content check by ID, so nobody has to compare IDs.
    Only a backup whose own check passed is good.
    """

    def __init__(self, checks, key, name):
        super().__init__(checks, key, name)
        self._attr_device_class = None

    @property
    def native_value(self):
        run = self.checks.data.get("last_run")
        return self.verdict(run)[:255] if run else None

    def verdict(self, run):
        if run["outcome"] == "failed":
            return f"Failed: {failed_stage(run)}"
        if any(agent.startswith("backblaze_b2.") for agent in run["failed_agents"] or []):
            return "Not in B2"
        backup_id = run["backup_id"]
        if backup_id is None:
            return "Interrupted" if run["outcome"] == "interrupted" else "Not confirmed: Home Assistant did not say which backup it made"
        report = self.checks.data["attempts"].get(backup_id, {})
        if report.get("status") == "valid":
            # A good backup says nothing about the ones that should have followed it.
            age = dt_util.utcnow() - dt_util.parse_datetime(self.checks.data["last_validated"])
            return "Good, next overdue" if age > OVERDUE else "Good"
        if self.checks.checking_id == backup_id:
            return "Checking"
        if report and not report["retryable"]:
            return f"Check failed: {report['error']}"
        reason = self.checks.data.get("scan_error") or report.get("error")
        return f"Not checked yet: {reason}" if reason else "Not checked yet"

    @property
    def extra_state_attributes(self):
        return {"backup_id": (self.checks.data.get("last_run") or {}).get("backup_id")}
