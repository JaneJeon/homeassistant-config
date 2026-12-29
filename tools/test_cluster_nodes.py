"""Check the Dell down alert in real Home Assistant, with made-up ping results.

packages/cluster_nodes.yaml is the real thing: the sensors, the automation and its
memory of what was reported. Fake are the ping results, the clock and the Telegram
entity. One test runs the real ping command, against this machine itself.

No network, no secrets, no messages sent.
"""

from datetime import timedelta
import logging
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

# First, because it puts the fake clock in place before Home Assistant is imported.
from test_cluster_backup import MORNING, PINGS, REPO, TELEGRAM, Clock

from homeassistant import bootstrap, config as conf_util, loader
from homeassistant.components import network, notify
from homeassistant.components.command_line.sensor import CommandSensorData
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import restore_state

ALERT = "automation.dells_down_alert"
REPORTED = "input_text.dells_reported_down"
ADDRESSES = {"optiplex-1": "10.222.249.11", "optiplex-2": "10.222.249.12"}


class FakeTelegram(notify.NotifyEntity):
    _attr_name = "Telegram"

    def __init__(self):
        self.entity_id = TELEGRAM
        self.sent = []
        self.broken = False

    async def async_send_message(self, message, title=None):
        if self.broken:
            raise HomeAssistantError("Telegram is not reachable")
        self.sent.append((title, message))


class ClusterNodesTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.at = MORNING
        self.answers = dict.fromkeys(ADDRESSES, "ON")
        test = self

        async def ping(data):
            (dell,) = [d for d, address in ADDRESSES.items() if f" {address} " in data.command]
            data.value = test.answers[dell]

        for patcher in (
            patch.object(CommandSensorData, "async_update", ping),
            # Home Assistant asks a public address for its own one.
            patch.object(network.util, "async_get_source_ip", return_value="127.0.0.1"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        await self.start()

    async def start(self, reported=None):
        """Start Home Assistant, with what it saved before a restart."""
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "packages").mkdir()
        shutil.copy(REPO / "packages/cluster_nodes.yaml", root / "packages")
        (root / "configuration.yaml").write_text(
            "homeassistant:\n"
            "  time_zone: America/Los_Angeles\n"
            "  packages: !include_dir_named packages\n"
            "notify:\n"
        )
        Clock.set(self.at)
        self.telegram = FakeTelegram()
        self.hass = hass = HomeAssistant(str(root))
        self.addAsyncCleanup(hass.async_stop, force=True)
        hass.config.skip_pip = True
        loader.async_setup(hass)
        config = await conf_util.async_hass_config_yaml(hass)

        async def saved(entity):
            return State(REPORTED, reported) if entity.entity_id == REPORTED and reported else None

        with patch.object(restore_state.RestoreEntity, "async_get_last_state", saved):
            self.assertIsNotNone(await bootstrap.async_from_config_dict(config, hass))
            await hass.async_block_till_done()
        await hass.data[notify.DATA_COMPONENT].async_add_entities([self.telegram])
        await hass.async_start()
        await hass.async_block_till_done()

    async def minutes(self, count, **answers):
        """Let that many minutes pass, a ping at :00 and a check at :30. Returns the messages."""
        self.answers |= {name.replace("_", "-"): value for name, value in answers.items()}
        for _ in range(count):
            self.at += timedelta(minutes=1)
            Clock.set(self.at)
            for dell in ("optiplex_1", "optiplex_2"):
                await self.hass.services.async_call(
                    "homeassistant",
                    "update_entity",
                    {"entity_id": f"binary_sensor.{dell}_answers"},
                    blocking=True,
                )
            Clock.set(self.at + timedelta(seconds=30))
            try:
                await self.hass.services.async_call(
                    "automation",
                    "trigger",
                    {"entity_id": ALERT, "skip_condition": False},
                    blocking=True,
                )
            except HomeAssistantError:
                self.assertTrue(self.telegram.broken)
            await self.hass.async_block_till_done()
        self.messages, self.telegram.sent[:] = list(self.telegram.sent), []
        return [title for title, _ in self.messages]

    async def test_quiet_while_both_answer(self):
        self.assertEqual(await self.minutes(12), [])

    async def test_a_dead_dell_is_reported_once_and_so_is_its_return(self):
        await self.minutes(6)
        self.assertEqual(await self.minutes(5, optiplex_2="OFF"), [])
        self.assertEqual(await self.minutes(1), ["optiplex-2 is down"])
        ((_, message),) = self.messages
        self.assertIn("optiplex-2 has not answered", message)
        self.assertEqual(await self.minutes(60), [])
        self.assertEqual(await self.minutes(5, optiplex_2="ON"), [])
        self.assertEqual(await self.minutes(1), ["Both Dells answer again"])
        self.assertEqual(await self.minutes(60), [])

    async def test_a_restart_of_a_dell_is_not_reported(self):
        await self.minutes(6)
        self.assertEqual(await self.minutes(4, optiplex_1="OFF"), [])
        self.assertEqual(await self.minutes(12, optiplex_1="ON"), [])

    async def test_a_dell_that_answers_now_and_then_stays_reported(self):
        await self.minutes(6, optiplex_1="OFF")
        for _ in range(5):
            self.assertEqual(await self.minutes(3, optiplex_1="ON"), [])
            self.assertEqual(await self.minutes(3, optiplex_1="OFF"), [])

    async def test_both_gone_at_once_is_one_message(self):
        self.assertEqual(
            await self.minutes(6, optiplex_1="OFF", optiplex_2="OFF"), ["Neither Dell answers"]
        )
        self.assertEqual(await self.minutes(6, optiplex_1="ON"), ["optiplex-2 is down"])
        self.assertEqual(await self.minutes(6, optiplex_2="ON"), ["Both Dells answer again"])

    async def test_the_second_one_a_little_later_is_told_too(self):
        self.assertEqual(await self.minutes(1, optiplex_1="OFF"), [])
        self.assertEqual(
            await self.minutes(6, optiplex_2="OFF"), ["optiplex-1 is down", "Neither Dell answers"]
        )

    async def test_no_ping_result_says_nothing(self):
        self.assertEqual(await self.minutes(30, optiplex_1=None), [])
        self.assertEqual(
            self.hass.states.get("binary_sensor.optiplex_1_answers").state, "unknown"
        )
        self.assertEqual(await self.minutes(6, optiplex_1="OFF"), ["optiplex-1 is down"])
        self.assertEqual(await self.minutes(30, optiplex_1=None), [])

    async def test_it_waits_while_the_internet_is_down(self):
        for target in PINGS:
            self.hass.states.async_set(target, "100")
        self.assertEqual(await self.minutes(20, optiplex_1="OFF"), [])
        self.hass.states.async_set(PINGS[0], "8.0")
        self.assertEqual(await self.minutes(1), ["optiplex-1 is down"])

    async def test_a_failed_send_is_tried_again(self):
        self.telegram.broken = True
        self.assertEqual(await self.minutes(10, optiplex_1="OFF"), [])
        self.telegram.broken = False
        self.assertEqual(await self.minutes(3), ["optiplex-1 is down"])

    async def test_it_waits_while_telegram_is_not_set_up(self):
        # Home Assistant skips an unavailable entity without an error, so the
        # run would go on and note the Dell as reported.
        self.telegram._attr_available = False
        self.telegram.async_write_ha_state()
        self.assertEqual(await self.minutes(10, optiplex_1="OFF"), [])
        self.telegram._attr_available = True
        self.telegram.async_write_ha_state()
        self.assertEqual(await self.minutes(3), ["optiplex-1 is down"])

    async def test_a_restart_of_home_assistant_does_not_repeat_or_forget(self):
        self.assertEqual(await self.minutes(6, optiplex_1="OFF"), ["optiplex-1 is down"])
        saved = self.hass.states.get(REPORTED).state
        await self.hass.async_stop(force=True)
        await self.start(reported=saved)
        self.assertEqual(await self.minutes(20), [])
        self.assertEqual(await self.minutes(6, optiplex_1="ON"), ["Both Dells answer again"])

    def test_the_real_ping_command(self):
        text = (REPO / "packages/cluster_nodes.yaml").read_text()
        for address in ADDRESSES.values():
            (command,) = [line.split("command: ")[1] for line in text.splitlines() if address in line]
            here = command.replace(address, "127.0.0.1")
            result = subprocess.run(here, shell=True, capture_output=True, text=True, timeout=15)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "ON\n", ""))


if __name__ == "__main__":
    unittest.main()
