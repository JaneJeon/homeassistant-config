# Native snapshot backup validation

This integration checks the actual encrypted B2 artifact before a complete-home backup advances the backup-health timestamp. Its domain, entity ids and service names keep the `native_snapshot` name so that automations and saved validation state keep working. It does not inspect native database exports.

## What is checked

The validator selects the existing configured Backblaze B2 agent and downloads the requested backup ID from that agent. It streams decryption using HA's existing backup key. It requires the HA configuration and the Paperless media in Share (`share/paperless/media/`). Every app and folder listed in the archive metadata must have a readable, authenticated component.

No app is required. A backup that contains apps, such as Paperless or the VictoriaMetrics and VictoriaLogs apps, is accepted. Each listed app must be present and readable. Its contents are not inspected.

The completed event and HA's built-in last-successful timestamp can advance despite an omitted app or folder. They are not the content-validation result. A deliberate partial backup does not replace a complete-home recovery point. A backup counts as complete-home when it includes Home Assistant and either was made with the automatic backup settings or lists the Share folder, including as a failed folder. The automatic check skips other backups, such as app-update backups and manual backups that leave out Share.

## Where a backup spent its time

Open `sensor.native_snapshot_backup_duration`. Its state is how long the last automatic backup took, and `slowest_stage` names the stage that took the most time. In this example it is the upload:

```yaml
state: 48 min
outcome: completed
slowest_stage: "Upload: 35 min 0 s (73%)"
stages:
  - "Starting: 3 s (0%)"
  - "App repositories and preparation: 1 s (0%)"
  - "Home Assistant: 2 min 30 s (5%)"
  - "Apps: 4 min 0 s (8%)"
  - "Folders: 6 min 0 s (13%)"
  - "Finishing the file: 5 s (0%)"
  - "Waiting for apps to restart: 20 s (1%)"
  - "Upload: 35 min 0 s (73%)"
  - "Deleting old backups: 0 s (0%)"
failed_stage: null
not_stored_in: []
backup_id: 5a3b1e00
```

The stages add up to the state. `stage_seconds` has the same times as numbers, for templates. While a backup runs, `running` shows its current stage, and the other attributes keep the last result.

### When there is no duration

The state is unknown unless the backup completed and reached every place it was meant for.

- `outcome: failed`: `failed_stage` says where. Don't rely on the `failed_reason` of Home Assistant's own backup event entity: it says `upload_failed` for every failure, even when the backup file was never created.
- `outcome: completed`, but `not_stored_in` lists a place such as B2: Home Assistant calls a backup completed even when B2 was not available, so the upload is missing from the times.
- `outcome: interrupted`: Home Assistant stopped during the backup. The finished stages keep their times. No slowest stage is named, because the one that was cut off may have been the slowest.

### What the times mean

Each stage lasts from the event that names it to the next event. Some stages hold more than their name says:

- Home Assistant sends no event for a step of Supervisor that it doesn't know. The time of that step, and a failure in it, land on the stage before. With Core 2026.12.3 and Supervisor 2026.12.4 these steps are `supervisor_config`, after the folders, and `copy_additional_locations`, after the file is finished.
- Upload covers reading the file from Supervisor, encrypting it if needed, sending it, and removing Supervisor's temporary copy.

Only automatic backups are timed. These are the scheduled ones, those from `backup.create_automatic`, and the one before a Core update. Manual and app-update backups are ignored.

### The content check

The content check runs after the backup and is not part of its duration. `sensor.native_snapshot_backup_check_duration` times the check of the newest checked backup:

```yaml
state: 12 min
outcome: valid
limited_by: Download from B2
stages:
  - "Finding the backup and opening the download: 0 s (0%)"
  - "Waiting for B2 data: 10 min 20 s (87%)"
  - "Decrypting and checking (can overlap the download): 1 min 30 s (13%)"
attempt: 1
backup_id: 5a3b1e00
```

`limited_by` names the slow part. The archive is checked while it downloads, so there is no separate download time, and the longest line is not always the slow part.

- `Download from B2`: the check ran out of data more than the download had to wait. A faster connection would shorten it.
- `Decrypting and checking`: the download had to wait for the check. A faster connection would not help.

The state and `limited_by` are unknown unless the backup passed. After a retry, the times are those of the last attempt only, and `attempt` is its number. `attempt` is empty for a backup that was first checked before these times existed.

### Which backup the times belong to

Compare `backup_id` on both sensors before you read them together. After a failed upload, for example, the check sensor still shows an older backup.

Home Assistant's backup events carry no ID, and the job ID it returns is not the backup ID. But the backup manager adds each new backup to its own list right between the upload and the cleanup. If exactly one entry is new there, it is this backup. If there is none, or more than one, the duration is still shown, but `backup_id` and `not_stored_in` are `null`: nothing then links it to a check or says whether it reached B2.

The lists of backups in B2 and in Supervisor can't be used for this. A backup made directly in Supervisor appears there without an event, and after a failed upload it can be the only new entry.

Neither sensor affects backup health. Only a passed content check advances `sensor.native_snapshot_backup_last_validated`.

## On the Overview

This section goes on the System tab, right after Supervisor. It takes the place of the Last backup tile there. Paste it as a new section in the dashboard's raw configuration editor:

```yaml
type: grid
cards:
  - type: heading
    heading: Backups
    badges:
      - type: entity
        entity: sensor.backup_backup_manager_state
        tap_action:
          action: more-info
        visibility:
          - condition: state
            entity: sensor.backup_backup_manager_state
            state: create_backup
  - type: tile
    entity: sensor.native_snapshot_backup_last_attempt
    name: Last attempt
    icon: mdi:cloud-upload
  - type: tile
    entity: sensor.native_snapshot_backup_last_validated
    name: Last good
    icon: mdi:cloud-check
  - type: tile
    entity: sensor.native_snapshot_backup_duration
    name: Duration
    icon: mdi:timer-outline
  - type: tile
    entity: sensor.native_snapshot_backup_duration
    name: Slowest stage
    icon: mdi:timer-alert-outline
    state_content: slowest_stage
```

Last good is when the newest backup that passed its content check was made. The other three tiles are about the last automatic backup that ended, good or not. Duration covers making and uploading it, not the check afterwards, and is Unknown when it did not finish or did not reach B2. The badge shows only while a backup is being made.

Last attempt says one of these:

- `Good`: this backup is in B2 and passed its own content check.
- `Good, next overdue`: it did, but no newer backup has passed for 36 hours. The Telegram alert for a stale backup uses the same limit.
- `Checking` or `Not checked yet`: it was made, but its check has not passed. If the check could not read it, the reason follows, and the check is tried again.
- `Check failed`: it is in B2, but its contents did not pass. The reason follows.
- `Failed`: Home Assistant could not make or upload it. The stage follows.
- `Not in B2`: Home Assistant calls it completed, but B2 was not available.
- `Interrupted`: Home Assistant stopped before it was done.
- `Not confirmed`: it completed, but its ID is not known, so no check can be matched to it.

Don't use Home Assistant's own `sensor.backup_last_successful_automatic_backup` for this. It moves forward even when the contents are bad or B2 was not available.

## States and actions

- `sensor.native_snapshot_backup_status` reports validation state and the latest checked artifact or retrieval error.
- `sensor.native_snapshot_backup_last_validated` is the creation time of the newest valid artifact, not the time a check ran. Rechecking older data cannot renew the 36-hour freshness clock.
- `sensor.native_snapshot_backup_last_restore_test` records a separate full restore test and its evidence digest. Archive validation does not establish that restoration was demonstrated.
- `sensor.native_snapshot_backup_duration` and `sensor.native_snapshot_backup_check_duration` show where the time went, as described above.
- `sensor.native_snapshot_backup_last_attempt` says whether the last automatic backup can be trusted.
- `native_snapshot_backups.validate` accepts `backup_id` for an explicit recheck. It requires an administrator when called by a user.
- `native_snapshot_backups.record_restore_test` accepts a validated `backup_id` and the SHA256 of an independently checked restore evidence report. Call it only after completing the actual isolated restore.

New complete-home backups are checked after completion and retried after startup. Transport failures retry; invalid archive contents remain failures until explicitly rechecked or superseded by a newer valid backup. A backup that B2 could not deliver is `unverified`, not `failed`, and has its own notification. Each problem of a backup is sent to Telegram once until a check of the newest backup passes, and again only if Telegram did not take the message. Content and upload warnings must remain open until a newer complete archive passes.

## Restore acceptance

Use the shipped `tools/native_restore_lab.py` and `tools/verify_native_restore.py` commands to repeat the recovery drill. The lab uses ARM64 HA OS with QEMU/HVF. Preload required public container images before locking the lab. The restore lock permanently forbids Internet preload mode for that lab disk.

Only after the lab is locked and running with restricted networking may a production backup be introduced. Restore the exact B2 artifact through HA/Supervisor and compare restored Paperless media with the archive manifest. Production-LAN access and Internet access must fail in the isolated guest.

For every backup, the `restore` command requires the backed-up Core version, the exact Paperless media, and every listed app registered at its backed-up version. Supervisor registers an app even when it cannot fetch the app's image, so the report also records each app's state. If an app was running when it was backed up but cannot start in the lab, for example because its USB device is missing, Supervisor reports the whole restore as failed.

Three apps get further checks when the backup lists them. The VictoriaMetrics, VictoriaLogs and Paperless apps must be running at the end, and the historical queries for each Victoria app must match. Each app counts on its own, so a backup may contain any of the three. The report names the checks that did not apply under `app_checks`, and the command prints them.

The command rejects these cases instead of treating the app as absent:

- The backup lists an app or folder but does not hold its data.
- The backup holds data for an app or folder that it does not list. Supervisor leaves this behind when saving a component fails.
- The expectations cover a Victoria app that the backup does not contain.
- The backup does not list one of the three apps, but the guest has it. A partial restore leaves older apps in place, so use a fresh lab.

Two gaps remain. If saving an app fails before Supervisor opens its archive, for example in the app's own pre-backup command, the backup holds neither data nor a listing. It then looks as if the app was never installed. Only the expectations can reveal that, and only for the Victoria apps. The historical queries compare counts, so changed values with an equal count would match. Paperless media is compared by name and content.

Supervisor normally requires Internet connectivity for a full restore. After checking the lab's isolation, the restore command ignores only its `internet_host` and `internet_system` job conditions in that disposable guest and records the settings in the proof. Health and free-space checks remain enabled. No network access is enabled. The command also checks the CLI's JSON result: an exit code of zero can accompany a rejected restore.

Keep the evidence report private: it records the backup ID, artifact digest, software versions, query comparisons and file-manifest comparisons. Repeat the full drill after changes to snapshot formats or restore/bootstrap code.

For a backup whose Supervisor metadata says `partial`, the command restores Home Assistant and every declared app and folder. That metadata reflects the configured content selection; the proof records the selection so omitted restore arguments cannot silently reduce the drill.

Run `tools/test_native_snapshot_real_faults.py` with a quiesced legacy baseline and its `--reference-time` to repeat actual ENOSPC and SIGKILL tests against the published VictoriaMetrics and VictoriaLogs app images. The preceding day must contain metrics and logs. The test uses disposable Linux Docker volumes, disables container networking, mounts the baseline read-only, and checks historical aggregates after recovery. Keep the source and result outside Git.

Create a local environment for the operator commands:

```sh
python3 -m venv /tmp/native-backup-tools
/tmp/native-backup-tools/bin/pip install -r tools/requirements-native-backup.txt
/tmp/native-backup-tools/bin/python tools/verify_native_restore.py --help
```

`download` requires the HA URL, the exact B2 agent and backup IDs, and a private token file. `validate` and `restore` read the encryption key from a private file. The tools refuse credentials in non-private files. Use `capture` before cutover to record fixed historical queries. The `restore` command requires the locked isolated lab, its SSH key, the encrypted archive and a new private report path. It also requires `--expectations` with the captured queries when the backup contains a VictoriaMetrics or VictoriaLogs app, and says so before it touches the guest. If one of the two apps was already removed when the backup was made, leave its queries out, for example with `jq '.queries |= map(select(.kind == "metrics"))'`. Supply `--ha-token-file` to verify the preserved HA account and the actual restored Core API; a running container or landing page alone cannot pass.
