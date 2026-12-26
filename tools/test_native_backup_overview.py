"""Check what the Backups section of the Overview says, against Home Assistant's real backup manager.

Everything here is synthetic. The section is read from the integration's README. Home
Assistant's state machine, backup manager and Supervisor backup code are its own. The
dashboard itself is not rendered: shown() follows the frontend's rules for a tile.

docker run --rm --network none -v "$PWD:/repo:ro" --entrypoint python3 \
  ghcr.io/home-assistant/home-assistant:2026.10.4 /repo/tools/test_native_backup_overview.py
"""
import asyncio
from datetime import timedelta
import importlib.util
import json
import logging
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import yaml

spec = importlib.util.spec_from_file_location('timing_tests', '/repo/tools/test_native_backup_timing.py')
timing = importlib.util.module_from_spec(spec); spec.loader.exec_module(timing)

from homeassistant.components.backup.manager import BackupManagerState
from homeassistant.helpers import device_registry, entity_registry
from homeassistant.helpers.entity_platform import EntityPlatform
from homeassistant.util import dt as dt_util
from custom_components.native_snapshot_backups import DOMAIN, sensor

README = Path('/repo/custom_components/native_snapshot_backups/README.md').read_text()
SECTION = yaml.safe_load(README.split('## On the Overview', 1)[1].split('```yaml\n', 1)[1].split('```', 1)[0])
HEADING, *TILES = SECTION['cards']
B2, LOCAL = timing.B2, timing.LOCAL


class OverviewTests(timing.TimingTests):
    async def start_home_assistant(self):
        await super().start_home_assistant()
        self.hass.config_entries = SimpleNamespace(async_wait_initialized=AsyncMock())
        device_registry.async_setup(self.hass)
        await device_registry.async_load(self.hass, load_empty=True)
        await entity_registry.async_load(self.hass, load_empty=True)
        platform = EntityPlatform(hass=self.hass, logger=logging.getLogger(__name__), domain='sensor', platform_name=DOMAIN,
                                  platform=sensor, scan_interval=timedelta(seconds=15), entity_namespace=None)
        entities = []
        await sensor.async_setup_platform(self.hass, {}, entities.extend)
        await platform.async_add_entities(entities)

    def shown(self):
        """Return the text of each tile, by its name."""
        text = {}
        for tile in TILES:
            state = self.hass.states.get(tile['entity']); content = tile.get('state_content', 'state')
            # A tile falls back to the state when the attribute it should show has no value.
            text[tile['name']] = state.state if content == 'state' or state.attributes.get(content) is None else state.attributes[content]
        return text

    def assert_shown(self, attempt, good, duration='unknown', slowest='unknown'):
        shown = self.shown()
        self.assertEqual(shown['Last attempt'], attempt)
        self.assertEqual(shown['Last good'], good)
        self.assertEqual(shown['Duration'] if duration == 'unknown' else round(float(shown['Duration'])), duration)
        self.assertEqual(shown['Slowest stage'], slowest)

    def made(self, backup_id):
        """Return when a backup was made, the way the Last good tile's state has it."""
        return dt_util.parse_datetime(self.b2.backups[backup_id].date).astimezone(dt_util.UTC).isoformat(timespec='seconds')

    async def good_backup(self):
        await self.daily_backup()
        good = self.made(self.run_data['backup_id'])
        self.assert_shown('Good', good, 48, 'Upload: 35 min 0 s (73%)')
        return good

    def bad_contents(self):
        """Make the next archive one that lists a folder it does not have."""
        real = timing.base.fixture.make
        return patch.object(timing.base.fixture, 'make', lambda flaw=None, apps=(): real(flaw='listed_missing_folder', apps=apps))

    # The section itself

    async def test_every_card_opens_an_entity_that_exists(self):
        self.assertEqual((SECTION['type'], HEADING['type'], HEADING['heading']), ('grid', 'heading', 'Backups'))
        for tile in TILES:
            self.assertLessEqual(set(tile), {'type', 'entity', 'name', 'icon', 'state_content'})  # No action but the default, which opens the entity
            self.assertEqual(tile['type'], 'tile')
            self.assertIsNotNone(self.hass.states.get(tile['entity']), tile['entity'])
        [badge] = HEADING['badges']; [condition] = badge['visibility']
        self.assertEqual(badge['tap_action'], {'action': 'more-info'})
        self.assertEqual(condition['entity'], badge['entity'])
        self.assertIn(condition['state'], list(BackupManagerState))
        # Home Assistant makes this entity itself. The cleanup of local backups reads it too.
        self.assertIn(badge['entity'], Path('/repo/packages/local_backup_cleanup.yaml').read_text())
        await self.daily_backup()
        for tile in TILES:
            if 'state_content' in tile: self.assertIn(tile['state_content'], self.hass.states.get(tile['entity']).attributes)

    async def test_nothing_is_claimed_before_the_first_timed_backup(self):
        self.assert_shown('unknown', 'unknown')

    async def test_no_secret_reaches_the_states(self):
        await self.daily_backup()
        states = json.dumps([state.as_dict() for state in self.hass.states.async_all()], default=str)
        self.assertNotIn(timing.KEY, states)
        self.assertEqual(set(self.hass.states.get('sensor.native_snapshot_backup_last_attempt').attributes), {'backup_id', 'friendly_name'})

    # A newer problem never looks like success

    async def test_bad_contents_of_a_newer_backup(self):
        good = await self.good_backup(); before = self.manager.config.data.last_completed_automatic_backup
        with self.bad_contents(): await self.daily_backup()
        self.assert_shown('Check failed: Declared or required backup component missing', good, 48, 'Upload: 35 min 0 s (73%)')
        # Home Assistant's own "last successful" time moved forward all the same.
        self.assertGreater(self.manager.config.data.last_completed_automatic_backup, before)

    async def test_newer_backup_that_never_reached_b2(self):
        good = await self.good_backup(); before = self.manager.config.data.last_completed_automatic_backup
        self.manager.config.data.create_backup.agent_ids = [LOCAL, B2]
        del self.manager.backup_agents[B2]
        await self.daily_backup()
        self.assert_shown('Not in B2', good, 'unknown', 'Upload: 35 min 0 s (73%)')
        self.assertGreater(self.manager.config.data.last_completed_automatic_backup, before)

    async def test_newer_backup_whose_upload_failed(self):
        good = await self.good_backup()
        self.b2.fail = timing.BackupAgentError('synthetic'); await self.daily_backup()
        self.assert_shown('Failed: Upload', good, 'unknown', 'Upload: 35 min 0 s (73%)')

    async def test_newer_backup_that_could_not_be_made(self):
        good = await self.good_backup()
        task = await self.begin(); self.work((('addons', 9),), done=False)
        self.supervisor.send('addons', done=True, errors=[{'type': 'BackupError', 'message': 'synthetic'}])
        await asyncio.gather(task, return_exceptions=True); await self.settle()
        self.assert_shown('Failed: Apps, or a step after it that Home Assistant did not name', good, 'unknown', 'Apps: 9 s (75%)')

    async def test_newer_backup_is_not_good_until_its_own_check_passes(self):
        good = await self.good_backup(); seen = []
        async def look(backup_id): seen.append(self.shown()); raise OSError('synthetic')
        with patch.object(self.b2, 'async_download_backup', side_effect=look): await self.daily_backup()
        self.assertEqual((seen[0]['Last attempt'], seen[0]['Last good']), ('Checking', good))
        self.assert_shown('Not checked yet: B2 archive could not be checked (OSError)', good, 48, 'Upload: 35 min 0 s (73%)')
        await self.checks.scan()  # The next try reads it
        self.assert_shown('Good', self.made(self.run_data['backup_id']), 48, 'Upload: 35 min 0 s (73%)')

    async def test_check_of_another_backup_does_not_count_for_the_newest(self):
        await self.good_backup(); older = self.run_data['backup_id']; good = self.made(older)
        with self.bad_contents(): await self.daily_backup()
        await self.checks.validate(older)
        self.assert_shown('Check failed: Declared or required backup component missing', good, 48, 'Upload: 35 min 0 s (73%)')
        # A good manual backup is a newer good one, but it does not repair the automatic one.
        self.b2.store(timing.entry('manual', (dt_util.utcnow() + timedelta(minutes=1)).isoformat(timespec='seconds'), home=True))
        await self.checks.validate('manual')
        self.assert_shown('Check failed: Declared or required backup component missing', self.made('manual'), 48, 'Upload: 35 min 0 s (73%)')

    async def test_good_manual_backup_does_not_hide_that_the_automatic_one_is_good(self):
        await self.good_backup()
        self.b2.store(timing.entry('manual', (dt_util.utcnow() + timedelta(minutes=1)).isoformat(timespec='seconds'), home=True))
        await self.checks.validate('manual')
        self.assertEqual(self.shown()['Last attempt'], 'Good')

    async def test_backup_without_a_known_id_is_not_called_good(self):
        async def second(): self.manager.known_backups.add(timing.entry('stranger', '2026-01-02T00:00:00+00:00'), {}, {}, {}, [])
        self.b2.during_upload = second
        await self.daily_backup()
        self.assertEqual(self.checks.data['status'], 'valid')  # A check passed, but nothing says whose
        self.assertEqual(self.shown()['Last attempt'], 'Not confirmed: Home Assistant did not say which backup it made')

    async def test_good_backup_does_not_hide_that_the_next_ones_are_missing(self):
        good = await self.good_backup(); now = dt_util.utcnow()
        for hours, attempt in ((35, 'Good'), (37, 'Good, next overdue')):
            with patch.object(sensor.dt_util, 'utcnow', return_value=now + timedelta(hours=hours)): await self.checks.scan()
            self.assert_shown(attempt, good, 48, 'Upload: 35 min 0 s (73%)')

    # Restarts

    async def test_restart_changes_nothing(self):
        for contents in (self.bad_contents, None):
            if contents:
                await self.good_backup()
                with contents(): await self.daily_backup()
            else: await self.daily_backup()
            before = self.shown()
            await self.kill_home_assistant(); await self.start_home_assistant()
            self.assertEqual(self.shown(), before)

    async def test_restart_during_the_upload(self):
        good = await self.good_backup()
        task = await self.begin(); self.work()
        self.b2.during_upload = asyncio.Event().wait
        await self.until(lambda: self.checks.data['current_run']['stage'] == 'upload_to_agents')
        self.assertEqual(self.shown()['Last attempt'], 'Good')  # The badge says that a new one is being made
        await self.kill_home_assistant(); await asyncio.gather(task, return_exceptions=True)
        await self.start_home_assistant()
        self.assert_shown('Interrupted', good)

    async def test_restart_during_the_check(self):
        good = await self.good_backup()
        self.b2.block = asyncio.Event()
        task = await self.begin(); self.work(); await task
        await self.until(lambda: self.shown()['Last attempt'] == 'Checking')
        newest = self.run_data['backup_id']
        await self.kill_home_assistant(); self.b2.block = None
        with patch.object(self.b2, 'async_list_backups', side_effect=timing.BackupAgentError('synthetic')): await self.start_home_assistant()
        self.assert_shown('Not checked yet: Cannot list backups from Backblaze B2', good, 48, 'Upload: 35 min 0 s (73%)')
        await self.checks.scan()
        self.assert_shown('Good', self.made(newest), 48, 'Upload: 35 min 0 s (73%)')


# The timing tests have their own file. Only their fake home is used here.
for name in dir(timing.TimingTests):
    if name.startswith('test_'): setattr(OverviewTests, name, None)


if __name__ == '__main__': unittest.main(verbosity=2)
