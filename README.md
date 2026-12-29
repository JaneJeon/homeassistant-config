# homeassistant-config

The Home Assistant config for the Green, as code. This repo is the source of truth for what it tracks.

## Rules

- Edit tracked files here, never on the Green or in the HA UI.
- `master` is what should be live. Every change to `master` must pass the config check first.
- Secrets never go in this repo. Real values live only in `secrets.yaml` on the Green. `secrets.fake.yaml` has the same keys with dummy values, for the check.

## Local setup

```
nvm use && npm install   # installs prettier, lint-staged and the husky hooks
brew install gitleaks    # the pre-commit hook refuses to run without it
npm run lint             # prettier check + inline-secret check
npm run format           # prettier write
```

Prettier skips `automations.yaml`, `scripts.yaml` and `scenes.yaml` because HA's UI rewrites them in its own style.

## Secret guard

Three layers, because no single one covers every way a commit reaches GitHub:

1. Local hook (`.husky/pre-commit`): prettier on staged files, gitleaks on the staged diff, then `tools/check-inline-secrets.py`. Installed by `npm install` (needs `brew install gitleaks`). Agents committing from their own sandboxes may not have it, so it is a convenience, not the guarantee.
2. CI (`.github/workflows/secret-scan.yaml`): the same two checks on every push and pull request, gitleaks over the full history.
3. GitHub push protection (on by default for public repos): blocks known token formats server-side for every pusher, including agents.

`tools/check-inline-secrets.py` is the HA-specific rule: any credential-shaped key (`password`, `token`, `api_key`, `Authorization`, ...) must be `!secret name`, never an inline value, and `secrets.yaml` is never committed. New secrets go into `secrets.yaml` on the Green by hand, plus a fake value in `secrets.fake.yaml`.

## What is tracked, and what is not

Tracked: automations, scripts, scenes, templates, packages, custom_templates, blueprints.

Not tracked, because Home Assistant keeps them in its internal `.storage` folder: integrations, devices, entity names, areas, labels, UI-made helpers and dashboards. HA's automatic backups cover those.

## How a change goes live

1. Change files on a branch, open a pull request.
2. GitHub runs Home Assistant's own config check (`.github/workflows/check.yaml`), at the version in `.ha-version` (Renovate bumps it after each HA release).
3. Merge to `master`.
4. Deploy happens by itself. The Git pull app polls GitHub every 5 minutes and fast-forwards the Green. Its own config check adds about a minute. `sensor.config_repo_head` notices the new commit within a minute, and the automation `Config repo - reload on new commit` runs `homeassistant.reload_all`, which checks the config first and refuses a broken one. No restart. To skip the wait, run `script.deploy_config`.

Nothing in GitHub can reach the Green: no deploy secrets, no inbound webhook. The Green only reaches out.

## Backups

Home Assistant's own automatic backup schedule makes one backup a day, at a time it picks between 04:45 and 05:45 Pacific. Its backup settings (Settings → System → Backups) set the content, encryption, B2 destination and retention. Keep it the only schedule: an automation that also calls `backup.create_automatic` makes a second daily backup.

Share is included because it holds the Paperless documents and other application data.

Backups on the Green's own disk are temporary (Jane, 2026-12-22). App updates leave one there: Supervisor's auto update always backs the app up first, and so does an update by hand with "Keep backup of the last version" on. Once the update is done it has no use, because the way back is the daily Backblaze backup. `packages/local_backup_cleanup.yaml` runs `scripts/prune_local_backups.py` every hour, which deletes the local copy of every backup at least 30 minutes old, unless a backup, restore or update is running. It removes only Supervisor's local location, so the Backblaze copies are out of its reach. If it starts failing, Telegram says so once.

For an extra backup with the same settings, run the `backup.create_automatic` action. The `native_snapshot_backups` integration reads the exact B2 artifact. It checks that every listed app and folder is present and readable, and that Home Assistant and the Paperless media in Share have data. No app is required. A failed or unreadable app or folder cannot silently count as a current complete backup.

Backup health uses `sensor.native_snapshot_backup_last_validated`. A completed upload is separate from content validation, and content validation is separate from a demonstrated full restore. See `custom_components/native_snapshot_backups/README.md` for the states and repeatable restore drill. Migration and recovery evidence belongs in the Craft session **VM and VL PagerDuty alerts — 2026-10-30**.

## Alerts

- Drift: `sensor.config_repo_drift` counts what on the Green differs from this repo. Its `changed` attribute lists tracked files that differ (edited, deleted or renamed), and `untracked` lists files git does not know. Above zero for 30 minutes means something was edited outside git, and the Telegram alert names the files. If git itself fails, the sensor goes unknown, and after 30 minutes the alert says the drift check is not working.
- Git pull stopped: if the app has been stopped for 5 minutes, HA starts it again. If it is still stopped after 30 minutes, a Telegram alert goes out.
- Behind: `sensor.config_repo_head` differing from `sensor.config_repo_github_master` for 15 minutes sends a Telegram alert: pulls are failing.

All of these check every 5 minutes, so they also catch a problem that already existed when HA started. Each alert repeats every 12 hours while the problem lasts.

Backups of the home cluster (the Dells) have their own alert, in `packages/cluster_backup.yaml`. If no nightly or weekly one has finished on time, or VictoriaLogs has not answered for 2 hours, Telegram says so at 9 AM Pacific, and again every morning until that changes.

The Dells themselves are watched by `packages/cluster_nodes.yaml`. The Green pings both every minute, because the cluster can't report its own death: it needs both Dells to work. Telegram says so when one has not answered for 5 minutes, and again when it has answered for 5 minutes.
