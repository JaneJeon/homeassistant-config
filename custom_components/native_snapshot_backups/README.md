# Native snapshot backup validation

This integration checks the actual encrypted B2 artifact before a complete-home backup advances the backup-health timestamp. Its domain, entity ids and service names keep the `native_snapshot` name so that automations and saved validation state keep working. It does not inspect native database exports.

## What is checked

The validator selects the existing configured Backblaze B2 agent and downloads the requested backup ID from that agent. It streams decryption using HA's existing backup key. It requires the HA configuration and the Paperless media in Share (`share/paperless/media/`). Every app and folder listed in the archive metadata must have a readable, authenticated component.

No app is required. A backup that contains apps, such as Paperless or the VictoriaMetrics and VictoriaLogs apps, is accepted. Each listed app must be present and readable. Its contents are not inspected.

The completed event and HA's built-in last-successful timestamp can advance despite an omitted app or folder. They are not the content-validation result. A deliberate partial backup does not replace a complete-home recovery point. A backup counts as complete-home when it includes Home Assistant and either was made with the automatic backup settings or lists the Share folder, including as a failed folder. The automatic check skips other backups, such as app-update backups and manual backups that leave out Share.

## States and actions

- `sensor.native_snapshot_backup_status` reports validation state and the latest checked artifact or retrieval error.
- `sensor.native_snapshot_backup_last_validated` is the creation time of the newest valid artifact, not the time a check ran. Rechecking older data cannot renew the 36-hour freshness clock.
- `sensor.native_snapshot_backup_last_restore_test` records a separate full restore test and its evidence digest. Archive validation does not establish that restoration was demonstrated.
- `native_snapshot_backups.validate` accepts `backup_id` for an explicit recheck. It requires an administrator when called by a user.
- `native_snapshot_backups.record_restore_test` accepts a validated `backup_id` and the SHA256 of an independently checked restore evidence report. Call it only after completing the actual isolated restore.

New complete-home backups are checked after completion and retried after startup. Transport failures retry; invalid archive contents remain failures until explicitly rechecked or superseded by a newer valid backup. Retrieval unavailability has its own notification. Content and upload warnings must remain open until a newer complete archive passes.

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
