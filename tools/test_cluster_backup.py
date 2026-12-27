"""Check the Dell backup alert in real Home Assistant, with made-up backup times.

packages/cluster_backup.yaml is the real thing: the REST sensors, their templates and
the automation. Fake are VictoriaLogs' answer, the clock and the Telegram entity. The
answers have the shape VictoriaLogs 1.55 gives to this query.

No network, no secrets, no messages sent.
"""

from datetime import datetime, timedelta
import json
import logging
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

# The clock has to be in place before Home Assistant is imported, because some
# modules keep their own reference to these functions.
REAL_TIME = time.time


class Clock:
    ahead = 0.0

    @classmethod
    def set(cls, moment):
        cls.ahead = moment.timestamp() - REAL_TIME()


time.time = lambda: REAL_TIME() + Clock.ahead

from homeassistant.util import dt as dt_util  # noqa: E402

dt_util.utcnow = lambda: datetime.fromtimestamp(time.time(), dt_util.UTC)
dt_util.now = lambda time_zone=None: datetime.fromtimestamp(
    time.time(), time_zone or dt_util.DEFAULT_TIME_ZONE
)

from homeassistant import bootstrap, config as conf_util, loader  # noqa: E402
from homeassistant.components import notify  # noqa: E402
from homeassistant.components.rest.data import RestData  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.helpers import update_coordinator  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
ALERT = "automation.dells_backup_alert"
TELEGRAM = "notify.telegram_bot_7842566738_7054392448"
NIGHTLY = "sensor.dell_nightly_backup_finished"
PINGS = ("sensor.packet_loss_google_dns", "sensor.packet_loss_cloudflare_dns")

# A Monday. Backups run at 2 AM Pacific, and on Sundays at 4 AM too.
MORNING = datetime.fromisoformat("2026-12-07T09:00:00-08:00")
LAST_NIGHT = "2026-12-07T10:06:12.345Z"
THE_NIGHT_BEFORE = "2026-12-06T10:06:12.345Z"
SUNDAY = "2026-12-06T12:06:12.345Z"
THE_SUNDAY_BEFORE = "2026-11-29T12:06:12.345Z"

bootstrap.DEFAULT_INTEGRATIONS = frozenset()
# A second reading within ten real seconds would otherwise be put off.
update_coordinator.REQUEST_REFRESH_DEFAULT_COOLDOWN = 0


class FakeTelegram(notify.NotifyEntity):
    _attr_name = "Telegram"

    def __init__(self, sent):
        self.entity_id = TELEGRAM
        self.sent = sent

    async def async_send_message(self, message, title=None):
        self.sent.append((title, message))


class ClusterBackupTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "packages").mkdir()
        shutil.copy(REPO / "packages/cluster_backup.yaml", root / "packages")
        (root / "configuration.yaml").write_text(
            "homeassistant:\n"
            "  time_zone: America/Los_Angeles\n"
            "  packages: !include_dir_named packages\n"
            "notify:\n"
        )
        self.at = MORNING
        Clock.set(self.at)
        self.answer = None
        self.sent = []
        test = self

        async def answer(rest, log_errors=True):
            rest.data = test.answer
            rest.headers = None if test.answer is None else {}

        patcher = patch.object(RestData, "async_update", answer)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.logs(nightly=LAST_NIGHT, weekly=SUNDAY)
        self.hass = hass = HomeAssistant(str(root))
        self.addAsyncCleanup(hass.async_stop, force=True)
        hass.config.skip_pip = True
        loader.async_setup(hass)
        config = await conf_util.async_hass_config_yaml(hass)
        self.assertIsNotNone(await bootstrap.async_from_config_dict(config, hass))
        await hass.data[notify.DATA_COMPONENT].async_add_entities([FakeTelegram(self.sent)])
        await hass.async_start()
        await hass.async_block_till_done()

    def logs(self, **finished):
        """What VictoriaLogs answers: the newest finish per kind."""
        self.answer = json.dumps(
            {
                "status": "success",
                "data": {
                    "resultType": "vector",
                    "result": [
                        {
                            "metric": {"__name__": "finished", "kind": kind},
                            "value": [1796662800.123, at],
                        }
                        for kind, at in finished.items()
                    ],
                },
            }
        )

    async def check(self, **later):
        """Read VictoriaLogs again, then run the automation's own check once."""
        self.at += timedelta(**later)
        Clock.set(self.at)
        await self.hass.services.async_call(
            "homeassistant", "update_entity", {"entity_id": NIGHTLY}, blocking=True
        )
        await self.hass.async_block_till_done()
        await self.hass.services.async_call(
            "automation", "trigger", {"entity_id": ALERT, "skip_condition": False}, blocking=True
        )
        await self.hass.async_block_till_done()
        messages, self.sent[:] = [m for _, m in self.sent], []
        return messages

    async def test_quiet_after_good_backups(self):
        self.assertEqual(self.hass.states.get(NIGHTLY).state, "2026-12-07T10:06:12+00:00")
        self.assertEqual(await self.check(), [])

    async def test_a_missing_night_is_reported_every_morning_until_one_finishes(self):
        self.logs(nightly=THE_NIGHT_BEFORE, weekly=SUNDAY)
        self.assertEqual(
            await self.check(), ["No nightly backup has finished since Sun, Dec 6 at 2:06 AM."]
        )
        self.assertEqual(await self.check(minutes=5), [])
        self.assertEqual(await self.check(hours=12), [])
        self.assertEqual(await self.check(hours=11, minutes=55), [
            "No nightly backup has finished since Sun, Dec 6 at 2:06 AM."
        ])
        self.logs(nightly="2026-12-09T10:06:12.345Z", weekly=SUNDAY)
        self.assertEqual(await self.check(days=1), [])

    async def test_a_message_late_in_the_day_does_not_delay_the_next_one(self):
        self.logs(nightly="2026-12-05T10:06:12.345Z", weekly=SUNDAY)
        self.assertEqual(len(await self.check(hours=12, minutes=5)), 1)
        self.assertEqual(await self.check(hours=11, minutes=54), [])
        self.assertEqual(len(await self.check(minutes=1)), 1)

    async def test_it_waits_while_the_internet_is_down(self):
        self.logs(nightly=THE_NIGHT_BEFORE, weekly=SUNDAY)
        for target in PINGS:
            self.hass.states.async_set(target, "100")
        self.assertEqual(await self.check(), [])
        self.hass.states.async_set(PINGS[0], "8.0")
        self.assertEqual(len(await self.check(hours=3)), 1)

    async def test_missing_ping_results_do_not_hold_it_back(self):
        self.logs(nightly=THE_NIGHT_BEFORE, weekly=SUNDAY)
        for target in PINGS:
            self.hass.states.async_set(target, "unavailable")
        self.assertEqual(len(await self.check()), 1)

    async def test_a_missing_sunday_is_reported_although_the_night_was_fine(self):
        self.logs(nightly=THE_NIGHT_BEFORE, weekly=THE_SUNDAY_BEFORE)
        self.assertEqual(
            await self.check(days=-1),
            ["No weekly backup has finished since Sun, Nov 29 at 4:06 AM."],
        )

    async def test_no_message_at_night(self):
        self.logs(nightly="2026-12-05T10:06:12.345Z", weekly=SUNDAY)
        self.assertEqual(await self.check(minutes=-1), [])
        self.assertEqual(len(await self.check(minutes=1)), 1)

    async def test_nothing_in_the_logs_is_not_a_good_backup(self):
        self.logs(weekly=SUNDAY)
        self.assertEqual(
            await self.check(), ["The logs of the last 9 days show no finished nightly backup."]
        )
        self.assertEqual(self.hass.states.get(NIGHTLY).state, "unknown")

    async def test_a_silent_log_server_is_said_as_that(self):
        self.answer = None
        self.assertEqual(await self.check(), [])
        self.assertEqual(self.hass.states.get(NIGHTLY).state, "unavailable")
        (message,) = await self.check(hours=2, minutes=1)
        self.assertIn("cannot tell", message)
        self.assertNotIn("No nightly", message)


if __name__ == "__main__":
    unittest.main()
