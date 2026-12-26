"""Check backup durations against Home Assistant's real backup manager.

Everything here is synthetic. The backup manager and the Supervisor backup code are
Home Assistant's own. Only the Supervisor API, the backup agents and the clock are fake.

docker run --rm --network none -v "$PWD:/repo:ro" --entrypoint python3 \
  ghcr.io/home-assistant/home-assistant:2026.10.4 /repo/tools/test_native_backup_timing.py
"""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
import uuid

sys.path.insert(0, '/repo')
spec = importlib.util.spec_from_file_location('integration_tests', '/repo/tools/test_native_backup_integration.py')
base = importlib.util.module_from_spec(spec); spec.loader.exec_module(base)

from aiohasupervisor.models import backups as supervisor_backups, jobs as supervisor_jobs
from homeassistant.components.backup import AgentBackup, BackupAgentError, BackupManagerError, Folder, IdleEvent
from homeassistant.components.backup.const import DATA_MANAGER
from homeassistant.components.backup.manager import (
    BackupManager, BackupManagerState, ReceiveBackupEvent, ReceiveBackupStage, ReceiveBackupState,
    RestoreBackupEvent, RestoreBackupStage, RestoreBackupState,
)
from homeassistant.components.hassio.backup import SupervisorBackupReaderWriter
from homeassistant.components.hassio.const import EVENT_SUPERVISOR_EVENT
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.util import dt as dt_util
import custom_components.native_snapshot_backups as integration
from custom_components.native_snapshot_backups import sensor, stream

B2, LOCAL = base.AGENT, 'hassio.local'
KEY = 'test password'
CLOUD = '.cloud_backup'
# The order of Supervisor 2026.12.4, with the older stage names that it still sends to
# Home Assistant. Home Assistant 2026.12.3 does not know supervisor_config.
DAILY = (('addon_repositories', 1), ('home_assistant', 150), ('addons', 240), ('folders', 360),
         ('supervisor_config', 2), ('finishing_file', 5), ('await_addon_restarts', 20))


class Clock:
    def __init__(self): self.now = 1000.0
    def __call__(self): return self.now
    def tick(self, seconds): self.now += seconds


class Supervisor:
    """The few Supervisor calls that Home Assistant makes for a backup."""

    def __init__(self, hass, clock):
        self.hass = hass; self.clock = clock; self.made = {}; self.job = None; self.fixed_slug = None
        self.first_stage = None; self.answer = None
        self.backups = SimpleNamespace(partial_backup=self.partial_backup, backup_info=self.backup_info,
                                       remove_backup=AsyncMock(), download_backup=AsyncMock())
        self.jobs = SimpleNamespace(get_job=self.get_job)

    async def partial_backup(self, options):
        self.clock.tick(3)
        slug = self.fixed_slug or hashlib.sha1(f'{dt_util.utcnow()} - {options.name}'.encode()).hexdigest()[:8]
        self.job = {'uuid': uuid.uuid4().hex, 'reference': slug, 'stage': self.first_stage, 'done': False, 'errors': []}
        self.made[slug] = supervisor_backups.BackupComplete(
            addons=[], compressed=True, date=dt_util.utcnow(), extra=options.extra,
            folders=[supervisor_backups.Folder.SHARE], homeassistant_exclude_database=False,
            homeassistant='2026.12.3' if options.homeassistant else None,
            location_attributes={CLOUD: supervisor_backups.BackupLocationAttributes(protected=True, size_bytes=10),
                                 '.local': supervisor_backups.BackupLocationAttributes(protected=True, size_bytes=10)},
            name=options.name, repositories=[], slug=slug, supervisor_version='2026.12.4',
            type=supervisor_backups.BackupType.PARTIAL)
        return SimpleNamespace(job_id=uuid.UUID(self.job['uuid']))

    async def backup_info(self, slug): return self.made[slug]

    async def get_job(self, job_id):
        job = supervisor_jobs.Job(name='backup_manager_partial_backup', reference=self.job['reference'], uuid=job_id,
                                  progress=0.0, stage=self.job['stage'], done=self.job['done'], errors=[],
                                  created=dt_util.utcnow(), child_jobs=[], extra=None)
        if self.answer: await self.answer.wait()
        return job

    def send(self, stage, done=False, errors=()):
        self.job |= {'stage': stage, 'done': done, 'errors': list(errors)}
        async_dispatcher_send(self.hass, EVENT_SUPERVISOR_EVENT, {'event': 'job', 'data': dict(self.job)})


class Agent(base.FakeAgent):
    def __init__(self, agent_id, clock):
        super().__init__(); self.agent_id = agent_id; self.domain, self.name = agent_id.split('.'); self.location = '.local'; self.clock = clock
        self.upload_seconds = 2100; self.delete_seconds = 0; self.fail = None; self.during_upload = None

    async def async_upload_backup(self, *, open_stream, backup, on_progress, **kwargs):
        on_progress(bytes_uploaded=1)
        self.clock.tick(self.upload_seconds)
        if self.during_upload: await self.during_upload()
        await asyncio.sleep(0)
        if self.fail: raise self.fail
        self.store(backup)

    def store(self, backup):
        self.backups[backup.backup_id] = backup
        # Supervisor dates the archive itself. Its form is what the validator requires.
        self.archives[backup.backup_id] = base.archive_for(backup.backup_id, datetime.fromisoformat(backup.date).astimezone(timezone.utc).isoformat())

    async def async_delete_backup(self, backup_id, **kwargs):
        self.clock.tick(self.delete_seconds); self.backups.pop(backup_id, None)

    async def async_list_backups(self, **kwargs): return list(self.backups.values())


def entry(backup_id, date, home=False):
    return AgentBackup(addons=[], backup_id=backup_id, date=date, database_included=home, extra_metadata={}, name=backup_id,
                       folders=[Folder.SHARE] if home else [], homeassistant_included=home,
                       homeassistant_version='2026.12.3' if home else None, protected=True, size=10)


class TimingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.clock = Clock(); self.discovered = []
        async def skip_discovery(*args): pass
        fake_time = SimpleNamespace(monotonic=self.clock)
        self.patches = [patch.object(integration.discovery, 'async_load_platform', side_effect=skip_discovery),
                        patch.object(integration, 'time', fake_time), patch.object(stream, 'time', fake_time)]
        for p in self.patches: p.start()
        self.b2 = Agent(B2, self.clock); self.local = Agent(LOCAL, self.clock)
        await self.start_home_assistant()
        self.checks.data['armed_at'] = '2026-01-01T00:00:00+00:00'

    async def start_home_assistant(self):
        self.hass = HomeAssistant(self.tmp.name)
        await issue_registry.async_load(self.hass)
        self.supervisor = Supervisor(self.hass, self.clock)
        with patch('homeassistant.components.hassio.backup.get_supervisor_client', return_value=self.supervisor):
            self.manager = BackupManager(self.hass, SupervisorBackupReaderWriter(self.hass))
        self.hass.data[DATA_MANAGER] = self.manager
        if stored := await self.manager.store.load():
            self.manager.config.load(stored['config']); self.manager.known_backups.load(stored['backups'])
        self.manager.backup_agents = {B2: self.b2, LOCAL: self.local}
        self.manager.config.data.create_backup.agent_ids = [B2]
        self.manager.config.data.create_backup.password = KEY
        await integration.async_setup(self.hass, {})
        self.checks = self.hass.data[integration.DOMAIN]
        self.checks.recorder.clock = self.clock
        self.manager.async_on_backup_event(IdleEvent())
        await self.settle()

    async def kill_home_assistant(self):
        """Drop the process as a power cut would, keeping only what is on disk."""
        stored = Path(self.tmp.name) / '.storage' / integration.DOMAIN
        await self.until(lambda: stored.exists() and json.loads(stored.read_text())['data'] == self.checks.data)
        disk = {p: p.read_bytes() for p in (Path(self.tmp.name) / '.storage').iterdir()}
        await self.stop_home_assistant()
        for path in (Path(self.tmp.name) / '.storage').iterdir(): path.unlink()
        for path, content in disk.items(): path.write_bytes(content)

    async def stop_home_assistant(self):
        for task in (self.manager._backup_task, self.manager._backup_finish_task):
            if task: task.cancel()
        await self.checks.stop()
        await self.hass.async_stop(force=True)

    async def asyncTearDown(self):
        await self.stop_home_assistant()
        for p in self.patches: p.stop()
        self.tmp.cleanup()

    async def settle(self):
        """Let the queued scan and its content checks finish."""
        await asyncio.sleep(.002)
        await self.until(lambda: not self.checks.tasks)

    async def until(self, condition):
        limit = time.monotonic() + 20
        while not condition():
            if time.monotonic() > limit: self.fail('Condition not reached')
            await asyncio.sleep(.002)

    async def begin(self, automatic=True):
        """Start a backup and return its task once Supervisor's job exists."""
        self.supervisor.job = None
        if automatic:
            create = self.manager.async_create_automatic_backup()
        else:
            create = self.manager.async_create_backup(
                agent_ids=[B2], include_addons=['synthetic_app'], include_all_addons=False, include_database=False,
                include_folders=None, include_homeassistant=False, name='App update', password=KEY)
        task = asyncio.create_task(create)
        await self.until(lambda: self.supervisor.job or task.done())
        for _ in range(5): await asyncio.sleep(0)
        return task

    def work(self, stages=DAILY, done=True):
        for stage, seconds in stages:
            self.supervisor.send(stage)
            self.clock.tick(seconds / 2)
            self.supervisor.send(stage)  # A repeat must not start the stage again
            self.clock.tick(seconds / 2)
        if done: self.supervisor.send(stages[-1][0], done=True)

    async def daily_backup(self):
        task = await self.begin(); self.work(); await task; await self.settle()

    @property
    def run_data(self): return self.checks.data['last_run']
    def entity(self, kind, key): return kind(self.checks, key, key)
    @property
    def backup_duration(self): return self.entity(sensor.BackupDurationSensor, 'duration')
    @property
    def check_duration(self): return self.entity(sensor.CheckDurationSensor, 'check_duration')

    # Where the time went

    async def test_stage_times_add_up_and_name_the_slow_stage(self):
        self.b2.delete_seconds = 4
        self.manager.config.data.retention.copies = 1
        self.b2.store(entry('older', '2026-01-02T00:00:00+00:00'))
        with patch.object(self.manager, 'is_our_automatic_backup', return_value=True), self.assertNoLogs(integration._LOGGER, 'ERROR'):
            began = self.clock.now
            await self.daily_backup()
        attributes = self.backup_duration.extra_state_attributes
        self.assertEqual(attributes['stage_seconds'], {
            'starting': 3, 'addon_repositories': 1, 'home_assistant': 150, 'addons': 240,
            'folders': 362,  # Home Assistant drops supervisor_config, so its 2 seconds land here
            'finishing_file': 5, 'await_addon_restarts': 20, 'upload_to_agents': 2100, 'cleaning_up': 4})
        self.assertEqual(self.backup_duration.native_value, 2885)
        self.assertEqual(self.backup_duration.native_value, self.clock.now - began)
        self.assertEqual(attributes['slowest_stage'], 'Upload: 35 min 0 s (73%)')
        self.assertEqual(attributes['stages'][3], 'Apps: 4 min 0 s (8%)')
        self.assertEqual((attributes['outcome'], attributes['failed_stage'], attributes['running']), ('completed', None, None))
        # The wall clock hardly moved, so it cannot be what measured this run.
        wall = datetime.fromisoformat(attributes['ended_at']) - datetime.fromisoformat(attributes['started_at'])
        self.assertLess(wall, timedelta(seconds=60))

    async def test_late_answer_with_an_older_stage_changes_nothing(self):
        # Home Assistant asks for the job once at the start, while it already gets its events.
        for old in ('home_assistant', 'addon_repositories'):
            with self.subTest(old):
                self.supervisor.first_stage = old; self.supervisor.answer = asyncio.Event()
                task = await self.begin()
                self.work((('home_assistant', 100), ('addons', 10)), done=False)
                self.supervisor.answer.set()
                for _ in range(5): await asyncio.sleep(0)
                self.assertEqual(self.checks.data['current_run']['stage'], 'addons')
                self.clock.tick(30)
                self.work((('folders', 7),)); await task
                self.assertEqual(self.run_data['stages'], {
                    'starting': 3, 'home_assistant': 100, 'addons': 40, 'folders': 7, 'upload_to_agents': 2100, 'cleaning_up': 0})

    async def test_running_backup_shows_its_stage_beside_the_last_result(self):
        await self.daily_backup(); first = self.run_data['backup_id']
        task = await self.begin(); shown = []
        unsubscribe = async_dispatcher_connect(self.hass, integration.SIGNAL, callback(
            lambda: shown.append(self.backup_duration.extra_state_attributes['running']['stage'])))
        self.supervisor.send('addons'); self.supervisor.send('folders'); unsubscribe()
        self.assertEqual(shown, ['Apps', 'Folders'])  # The sensor is told of each stage as it begins
        attributes = self.backup_duration.extra_state_attributes
        self.assertEqual(attributes['running']['stage'], 'Folders')
        self.assertEqual((attributes['backup_id'], attributes['outcome']), (first, 'completed'))
        self.work((('folders', 1),)); await task

    # Which backup a run made

    async def test_run_and_content_check_agree_on_the_backup_id(self):
        await self.daily_backup()
        slug = self.supervisor.job['reference']
        self.assertEqual(self.run_data['backup_id'], slug)
        self.assertNotEqual(slug, self.supervisor.job['uuid'])  # Home Assistant's backup_job_id is another ID
        self.assertEqual(self.check_duration.extra_state_attributes['backup_id'], slug)
        self.assertEqual(self.checks.data['last_validated_id'], slug)

    async def test_agent_listings_cannot_identify_the_run_but_the_managers_list_can(self):
        async def listing(): return set((await self.manager.async_get_backups())[0])
        async def made_in_supervisor():  # Home Assistant sends no event for such a backup
            nonlocal before
            before = await listing()
            stranger = f'direct{len(before)}'; self.local.backups[stranger] = entry(stranger, dt_util.utcnow().isoformat())
        before = None; self.b2.during_upload = made_in_supervisor
        await self.daily_backup()
        slug = self.supervisor.job['reference']
        self.assertEqual(await listing() - before, {slug, 'direct0'})
        self.assertEqual(self.run_data['backup_id'], slug)
        # After a failed upload the only new entry in the listings is the wrong backup.
        self.b2.fail = BackupAgentError('synthetic')
        await self.daily_backup()
        self.assertEqual(await listing() - before, {'direct2'})
        self.assertEqual(self.run_data['backup_id'], self.supervisor.job['reference'])

    async def test_deleted_older_backup_does_not_disturb_the_id(self):
        await self.daily_backup(); older = self.run_data['backup_id']
        async def delete(): await self.manager.async_delete_backup(older)
        self.b2.during_upload = delete
        await self.daily_backup()
        self.assertIsNone(self.manager.known_backups.get(older))
        self.assertEqual(self.run_data['backup_id'], self.supervisor.job['reference'])
        self.assertNotEqual(self.run_data['backup_id'], older)

    async def test_id_seen_before_is_not_claimed(self):
        self.supervisor.fixed_slug = 'same1234'
        await self.daily_backup()
        self.assertEqual(self.run_data['backup_id'], 'same1234')
        await self.daily_backup()
        self.assertIsNone(self.run_data['backup_id'])
        self.assertEqual(self.backup_duration.native_value, 2881)

    async def test_two_new_ids_are_not_guessed_between(self):
        async def second():
            self.manager.known_backups.add(entry('stranger', '2026-01-02T00:00:00+00:00'), {}, {}, {}, [])
        self.b2.during_upload = second
        await self.daily_backup()
        self.assertIsNone(self.run_data['backup_id'])
        self.assertEqual(self.run_data['outcome'], 'completed')

    async def test_changed_home_assistant_interface_only_loses_the_id(self):
        with patch.object(type(self.manager.known_backups), 'to_list', side_effect=AttributeError):
            await self.daily_backup()
        self.assertIsNone(self.run_data['backup_id'])
        self.assertEqual(self.run_data['stages']['upload_to_agents'], 2100)

    # Failures and retries

    async def test_failed_upload_names_the_upload_and_not_the_cleanup(self):
        await self.daily_backup(); older = self.run_data['backup_id']; validated = self.checks.data['last_validated']
        self.b2.fail = BackupAgentError('synthetic')
        await self.daily_backup()
        attributes = self.backup_duration.extra_state_attributes
        self.assertEqual((attributes['outcome'], attributes['failed_stage'], attributes['not_stored_in']), ('failed', 'Upload', [B2]))
        self.assertIsNone(self.backup_duration.native_value)
        self.assertEqual(attributes['stage_seconds']['upload_to_agents'], 2100)
        # The ID is known, but the only content check belongs to the older backup and says so.
        self.assertEqual(attributes['backup_id'], self.supervisor.job['reference'])
        self.assertEqual(self.check_duration.extra_state_attributes['backup_id'], older)
        self.assertEqual(self.checks.data['last_validated'], validated)

    async def test_completed_backup_that_never_reached_b2_has_no_duration(self):
        self.manager.config.data.create_backup.agent_ids = [LOCAL, B2]
        del self.manager.backup_agents[B2]
        task = await self.begin(); self.work(); await task; await self.settle()
        attributes = self.backup_duration.extra_state_attributes
        self.assertEqual((attributes['outcome'], attributes['not_stored_in']), ('completed', [B2]))  # Home Assistant calls it a success
        self.assertIsNone(self.backup_duration.native_value)

    async def test_retry_after_failed_upload_is_a_new_run_with_its_own_id(self):
        self.b2.fail = BackupAgentError('synthetic')
        await self.daily_backup(); failed = self.run_data['backup_id']
        self.b2.fail = None
        await self.daily_backup()
        self.assertEqual(self.run_data['outcome'], 'completed')
        self.assertNotIn(self.run_data['backup_id'], (None, failed))
        self.assertEqual(self.run_data['stages']['upload_to_agents'], 2100)
        self.assertEqual(self.check_duration.extra_state_attributes['backup_id'], self.run_data['backup_id'])

    async def test_failed_creation_is_not_blamed_on_the_upload(self):
        reasons = []
        self.manager.async_subscribe_events(lambda event: reasons.append(getattr(event, 'reason', None)))
        task = await self.begin(); self.work((('home_assistant', 150), ('addons', 9)), done=False)
        self.supervisor.send('addons', done=True, errors=[{'type': 'BackupError', 'message': 'synthetic'}])
        with self.assertRaises(BackupManagerError): await task
        self.assertIn('upload_failed', reasons)  # What Home Assistant says
        attributes = self.backup_duration.extra_state_attributes
        self.assertEqual((attributes['outcome'], attributes['backup_id'], attributes['not_stored_in']), ('failed', None, None))
        self.assertEqual(attributes['failed_stage'], 'Apps, or a step after it that Home Assistant did not name')

    async def test_backup_that_cannot_start_has_no_duration(self):
        with patch.object(self.supervisor.backups, 'partial_backup', side_effect=RuntimeError('synthetic')):
            with self.assertRaises(RuntimeError): await (await self.begin())
        self.assertEqual((self.run_data['outcome'], list(self.run_data['stages'])), ('failed', ['starting']))
        self.assertIsNone(self.backup_duration.native_value)

    # Other work at the same time

    async def test_app_update_backup_does_not_replace_the_daily_backup(self):
        await self.daily_backup(); daily = dict(self.run_data)
        task = await self.begin(automatic=False)
        self.assertIsNone(self.checks.data.get('current_run'))
        self.work((('addons', 5),)); await task; await self.settle()
        self.assertEqual(self.run_data, daily)
        await self.daily_backup()  # The next automatic one is told apart again
        self.assertNotEqual(self.run_data['backup_id'], daily['backup_id'])

    async def test_second_request_is_refused_and_leaves_the_run_alone(self):
        task = await self.begin(); self.work((('home_assistant', 50),), done=False)
        with self.assertRaises(BackupManagerError): await self.manager.async_create_automatic_backup()
        with self.assertRaises(BackupManagerError): await self.manager.async_receive_backup(agent_ids=[LOCAL], contents=None)
        self.work((('addons', 7),)); await task
        self.assertEqual(self.run_data['stages'], {'starting': 3, 'home_assistant': 50, 'addons': 7, 'upload_to_agents': 2100, 'cleaning_up': 0})
        self.assertEqual(self.run_data['backup_id'], self.supervisor.job['reference'])

    async def test_uploaded_file_and_restore_are_not_backups(self):
        await self.daily_backup(); daily = dict(self.run_data)
        self.checks.recorder.last_attempt = None  # So that only the type of the event can rule it out
        for event in (ReceiveBackupEvent(reason=None, stage=None, state=ReceiveBackupState.IN_PROGRESS),
                      ReceiveBackupEvent(reason=None, stage=ReceiveBackupStage.UPLOAD_TO_AGENTS, state=ReceiveBackupState.IN_PROGRESS),
                      ReceiveBackupEvent(reason=None, stage=None, state=ReceiveBackupState.COMPLETED),
                      RestoreBackupEvent(reason=None, stage=None, state=RestoreBackupState.IN_PROGRESS),
                      RestoreBackupEvent(reason=None, stage=RestoreBackupStage.FOLDERS, state=RestoreBackupState.IN_PROGRESS),
                      IdleEvent()):
            self.manager.async_on_backup_event(event)
        await self.settle()
        self.assertNotIn('current_run', self.checks.data)
        self.assertEqual(self.run_data, daily)

    async def test_broken_timing_cannot_fail_a_backup_or_its_content_check(self):
        with patch.object(self.checks.recorder, 'observe', side_effect=RuntimeError('synthetic')), self.assertLogs(integration._LOGGER, 'ERROR'):
            await self.daily_backup()
        self.assertEqual(self.manager.state, BackupManagerState.IDLE)
        self.assertEqual(self.checks.data['last_validated_id'], self.supervisor.job['reference'])

    # Restarts

    async def test_power_cut_during_upload_leaves_the_duration_unknown(self):
        task = await self.begin(); self.work()
        self.b2.during_upload = asyncio.Event().wait
        await self.until(lambda: self.checks.data['current_run']['stage'] == 'upload_to_agents')
        self.supervisor.made.clear()
        await self.kill_home_assistant()
        await asyncio.gather(task, return_exceptions=True)
        self.b2.during_upload = None
        self.clock.now = 5.0  # A monotonic clock starts over with the machine
        await self.start_home_assistant()
        attributes = self.backup_duration.extra_state_attributes
        self.assertIsNone(self.backup_duration.native_value)
        self.assertEqual((attributes['outcome'], attributes['backup_id'], attributes['ended_at']), ('interrupted', None, None))
        self.assertIsNone(attributes['slowest_stage'])
        self.assertEqual(attributes['stages'][-1], 'Upload: not known, the end was not seen')
        self.assertIn('Folders: 6 min 2 s', attributes['stages'])
        self.assertNotIn('upload_to_agents', attributes['stage_seconds'])
        await self.daily_backup()
        self.assertEqual((self.backup_duration.native_value, self.run_data['backup_id']), (2881, self.supervisor.job['reference']))

    async def test_power_cut_during_cleanup_keeps_the_id_and_not_the_total(self):
        async def hang(backup_id, **kwargs): await asyncio.Event().wait()
        self.manager.config.data.retention.copies = 1
        self.b2.store(entry('older', '2026-01-02T00:00:00+00:00'))
        with patch.object(self.manager, 'is_our_automatic_backup', return_value=True), patch.object(self.b2, 'async_delete_backup', hang):
            task = await self.begin(); self.work()
            await self.until(lambda: self.checks.data['current_run']['stage'] == 'cleaning_up')
            slug = self.supervisor.job['reference']
            await self.kill_home_assistant()
            await asyncio.gather(task, return_exceptions=True)
        await self.start_home_assistant()
        self.assertEqual((self.run_data['outcome'], self.run_data['backup_id']), ('interrupted', slug))
        self.assertIsNone(self.backup_duration.native_value)

    async def test_result_and_order_survive_a_restart(self):
        await self.daily_backup()
        before = (self.backup_duration.native_value, self.backup_duration.extra_state_attributes, self.check_duration.extra_state_attributes)
        await self.kill_home_assistant(); await self.start_home_assistant()
        after = (self.backup_duration.native_value, self.backup_duration.extra_state_attributes, self.check_duration.extra_state_attributes)
        self.assertEqual(after, before)
        self.assertEqual(list(after[1]['stage_seconds']), list(before[1]['stage_seconds']))

    async def test_data_stored_before_timing_existed_loads(self):
        self.checks.data['attempts']['old'] = {'backup_id': 'old', 'status': 'valid'}
        self.checks.data['latest_backup_id'] = 'old'
        await self.checks.save(); await self.kill_home_assistant(); await self.start_home_assistant()
        for item in (self.backup_duration, self.check_duration): self.assertIsNone(item.native_value)
        self.assertEqual(self.backup_duration.extra_state_attributes, {'running': None})
        self.assertEqual(self.check_duration.extra_state_attributes, {})
        self.b2.store(entry('old', '2026-01-02T00:00:00+00:00', home=True))
        await self.checks.validate('old')
        # Earlier checks were not counted, so no count is made up.
        self.assertIsNone(self.check_duration.extra_state_attributes['attempt'])

    # Freshness and content checks stay separate

    async def test_finished_backup_does_not_move_freshness(self):
        await self.daily_backup(); validated = self.checks.data['last_validated']
        with patch.object(self.b2, 'async_download_backup', side_effect=OSError('synthetic')):
            await self.daily_backup()
        self.assertEqual(self.backup_duration.native_value, 2881)
        self.assertEqual(self.checks.data['last_validated'], validated)
        self.assertNotEqual(self.checks.data['last_validated_id'], self.run_data['backup_id'])
        self.assertIsNone(self.check_duration.native_value)
        self.assertEqual(self.check_duration.extra_state_attributes['outcome'], 'unverified')

    async def test_older_backup_checked_right_after_the_run_is_not_taken_for_it(self):
        self.b2.store(entry('older', '2026-01-02T00:00:00+00:00', home=True))
        self.checks.data['attempts']['older'] = {'backup_id': 'older', 'status': 'failed', 'retryable': True}
        await self.daily_backup()
        self.assertEqual(self.b2.downloaded, ['older', self.run_data['backup_id']])
        self.b2.store(entry('oldest', '2026-01-01T12:00:00+00:00', home=True))
        for name in ('older', 'oldest'): await self.checks.validate(name)  # Asked for by hand, later
        self.assertEqual(self.check_duration.extra_state_attributes['backup_id'], self.run_data['backup_id'])

    @contextmanager
    def check_of_ten_chunks(self, download=0, work=0):
        """Let each of ten chunks of a backup take this long to arrive and to check."""
        add = base.fixture.add; self.arrived = []; self.worked = []
        def add_scan(tar, name, value, kind=None):  # Large enough to need many reads
            return add(tar, name, os.urandom(300_000) if name.endswith('media/a.txt') else value, kind)
        async def download_backup(backup_id):
            data = self.b2.archives[backup_id]; size = len(data) // 10 + 1
            async def chunks():
                for i in range(0, len(data), size):
                    if download: await self.slow_arrival(download)
                    self.arrived.append(i); yield data[i:i + size]
            return chunks()
        real = integration.validate_archive
        def validate(reader, **options):
            class Slow:
                def read(_, size=-1):
                    chunk = reader.read(size)
                    if work and len(self.worked) < 10:
                        # A fast download is held up by the full queue, or is done, before the work starts.
                        while not (download or reader.queue._putters or reader.producer.done()): time.sleep(.001)
                        self.worked.append(len(self.arrived)); self.clock.tick(work)
                    return chunk
            return real(Slow(), **options)
        with (patch.object(base.fixture, 'add', add_scan), patch.object(integration, 'validate_archive', validate),
              patch.object(self.b2, 'async_download_backup', side_effect=download_backup)):
            yield

    def store_one(self): self.b2.store(entry('one', '2026-01-02T00:00:00+00:00', home=True))

    async def slow_arrival(self, seconds):
        """Let time pass while the check has nothing left to do but wait."""
        while not (self.checks.reader.pending and not self.checks.reader.pending.done()): await asyncio.sleep(0)
        self.clock.tick(seconds)

    async def test_slow_download_is_named_as_the_limit_of_the_check(self):
        with self.check_of_ten_chunks(download=60, work=10): self.store_one(); await self.checks.scan()
        attributes = self.check_duration.extra_state_attributes
        self.assertEqual(attributes['limited_by'], 'Download from B2')
        self.assertEqual(attributes['stage_seconds'], {'open_download': 0, 'wait_for_data': 600, 'decrypt_and_check': 100})
        self.assertEqual(self.check_duration.native_value, 700)

    async def test_slow_check_is_named_as_the_limit_while_the_download_continues(self):
        with self.check_of_ten_chunks(work=60): self.store_one(); await self.checks.scan()
        attributes = self.check_duration.extra_state_attributes
        self.assertEqual(attributes['limited_by'], 'Decrypting and checking')
        self.assertEqual(attributes['stage_seconds'], {'open_download': 0, 'wait_for_data': 0, 'decrypt_and_check': 600})
        self.assertGreater(self.worked[0], 1)  # More data had arrived before the first piece was checked

    async def test_check_that_goes_on_after_the_download_is_the_limit(self):
        self.store_one()  # So small that all of it has arrived before the first work
        with self.check_of_ten_chunks(work=60): await self.checks.scan()
        self.assertEqual(self.check_duration.extra_state_attributes['stage_seconds']['wait_for_data'], 0)
        self.assertEqual(self.check_duration.extra_state_attributes['limited_by'], 'Decrypting and checking')

    async def test_limit_is_not_simply_the_longer_part(self):
        # The download lasted the whole check, and the check worked during most of it.
        def limit(**seconds):
            began = self.clock.now - 2410
            return integration.NativeBackupChecks.check_timing(began, dt_util.utcnow(), SimpleNamespace(**seconds), None)['limited_by']
        self.assertEqual(limit(waited=600, consumed=2400, held=0), 'download')
        self.assertEqual(limit(waited=600, consumed=2400, held=900), 'decrypt_and_check')
        self.assertEqual(limit(waited=5, consumed=20, held=0), 'open_download')

    async def test_time_to_open_the_download_is_separate(self):
        self.store_one(); real = self.b2.async_download_backup
        async def slow_open(backup_id): self.clock.tick(90); return await real(backup_id)
        with patch.object(self.b2, 'async_download_backup', side_effect=slow_open): await self.checks.scan()
        attributes = self.check_duration.extra_state_attributes
        self.assertEqual((attributes['limited_by'], attributes['stage_seconds']['open_download']),
                         ('Finding the backup and opening the download', 90))

    async def test_retried_check_counts_attempts_and_times_only_the_last(self):
        self.store_one()
        async def broken(backup_id):
            async def chunks():
                await self.slow_arrival(300); yield b'partial'
                raise OSError('synthetic')
            return chunks()
        with patch.object(self.b2, 'async_download_backup', side_effect=broken): await self.checks.scan()
        self.assertIsNone(self.check_duration.native_value)
        attributes = self.check_duration.extra_state_attributes
        self.assertEqual((attributes['outcome'], attributes['limited_by'], attributes['stage_seconds']['wait_for_data']), ('unverified', None, 300))
        with self.check_of_ten_chunks(download=4): self.store_one(); await self.checks.scan()
        attributes = self.check_duration.extra_state_attributes
        self.assertEqual((attributes['outcome'], attributes['attempt'], attributes['backup_id']), ('valid', 2, 'one'))
        self.assertEqual(self.check_duration.native_value, 40)

    async def test_waiting_for_another_check_is_not_counted(self):
        for name in ('one', 'two'): self.b2.store(entry(name, '2026-01-02T00:00:00+00:00', home=True))
        await self.checks.lock.acquire()
        task = asyncio.create_task(self.checks.validate('two'))
        for _ in range(5): await asyncio.sleep(0)
        self.clock.tick(600); self.checks.lock.release()
        self.assertEqual(sum((await task)['timing']['stages'].values()), 0)


if __name__ == '__main__': unittest.main(verbosity=2)
