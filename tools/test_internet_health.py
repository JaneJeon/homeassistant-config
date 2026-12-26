"""Replay internet trouble against the tracked alert package, in real Home Assistant.

Everything between the ping results and the Telegram text is the real thing:
packages/internet_health.yaml, the Ping integration, the template and statistics
sensors, the recorder, state restore, and the two automations. Only three things
are fake: the answer to a ping, the clock, and the Telegram entity.

No network, no secrets, no messages sent. Forty minutes take about a second. The two
targets have reserved documentation addresses (RFC 5737), never the real ones.
"""

import asyncio
from datetime import datetime
import logging
import os
from pathlib import Path
import shutil
import socket
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

# The clock has to be in place before Home Assistant is imported, because some
# modules keep their own reference to these functions.
REAL_TIME, REAL_MONOTONIC = time.time, time.monotonic
START = datetime.fromisoformat("2026-12-01T14:00:00-08:00").timestamp()


class Clock:
    """Real time, plus every jump the tests have made."""

    skipped = 0.0
    began = REAL_MONOTONIC()

    @classmethod
    def elapsed(cls):
        return REAL_MONOTONIC() - cls.began + cls.skipped


time.time = lambda: START + Clock.elapsed()

# Home Assistant always opens its web server, so give it a port nothing else uses.
with socket.create_server(("127.0.0.1", 0)) as free:
    os.environ["SETUP_PORT"] = str(free.getsockname()[1])

from homeassistant.util import dt as dt_util  # noqa: E402

dt_util.utcnow = lambda: datetime.fromtimestamp(time.time(), dt_util.UTC)
dt_util.now = lambda time_zone=None: datetime.fromtimestamp(
    time.time(), time_zone or dt_util.DEFAULT_TIME_ZONE
)

from homeassistant import bootstrap, config as conf_util, loader  # noqa: E402
from homeassistant.components import network, notify  # noqa: E402
from homeassistant.const import MAJOR_VERSION, MINOR_VERSION  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.exceptions import HomeAssistantError  # noqa: E402
from homeassistant.helpers import entity_registry as er, restore_state  # noqa: E402
from homeassistant.helpers.recorder import get_instance  # noqa: E402
from icmplib import Host  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
GOOGLE, CLOUDFLARE = "192.0.2.8", "192.0.2.1"
TARGETS = {GOOGLE: "google_dns", CLOUDFLARE: "cloudflare_dns"}
TILE = "binary_sensor.internet_degraded"
ROUTER = "sensor.mikrotik_packet_loss"
TELEGRAM = "notify.telegram_bot_7842566738_7054392448"

LOSING = "Internet losing pings"
RECOVERED = "Internet back under 3% loss"
PARTLY = "Internet only partly recovered"
UNKNOWN = "Internet recovery unknown"

# Home Assistant also contacts its makers and GitHub by itself, and looks up its own
# address by way of a public one. Leave those parts out, and keep the lookup local.
bootstrap.DEFAULT_INTEGRATIONS = bootstrap.DEFAULT_INTEGRATIONS - {
    "analytics",
    "brands",
    "marketplace",
}
network.PUBLIC_TARGET_IP = network.MDNS_TARGET_IP = network.util.MDNS_TARGET_IP = "127.0.0.1"


class SkippingLoop(asyncio.SelectorEventLoop):
    """An event loop whose clock the tests can move forward."""

    def time(self):
        return Clock.elapsed()

    def next_timer(self):
        return min((t.when() for t in self._scheduled if not t.cancelled()), default=None)

    def busy(self):
        return bool(self._ready)

    def cancel_timers(self):
        for timer in list(self._scheduled):
            timer.cancel()


class FakeTelegram(notify.NotifyEntity):
    _attr_name = "Telegram"

    def __init__(self, sent):
        self.entity_id = TELEGRAM
        self.sent = sent
        self.broken = False

    async def async_send_message(self, message, title=None):
        self.sent.append((dt_util.now(), title, message))
        if self.broken:
            raise HomeAssistantError("Telegram is unreachable")


class FakeInternet:
    """Answers the Ping integration. A loss is a percentage, or a failure mode."""

    def __init__(self):
        self.loss = {GOOGLE: 0, CLOUDFLARE: 0}
        self.results = {GOOGLE: [], CLOUDFLARE: []}
        self.instant = True
        self.stopping = asyncio.Event()

    async def ping(self, address, count=4, **_):
        if not count:
            return Host(address, 0, [])
        if not self.instant:
            # Thirty pings, one a second, and up to a second for each lost reply.
            loss = self.loss[address]
            await self.wait(29 + (30 * loss / 100 if isinstance(loss, int) else 0))
        while self.loss[address] == "hangs":
            await self.wait(5)
        loss = self.loss[address]
        if loss == "fails":
            raise OSError("ping could not run")
        self.results[address].append(time.time())
        return Host(address, 100, [12.0] * (100 - loss))

    async def wait(self, seconds):
        try:
            async with asyncio.timeout(seconds):
                await self.stopping.wait()
        except TimeoutError:
            return
        raise OSError("Home Assistant is stopping")


class InternetHealthTest(unittest.IsolatedAsyncioTestCase):
    loop_factory = SkippingLoop

    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "packages").mkdir()
        shutil.copy(REPO / "packages/internet_health.yaml", self.root / "packages")
        (self.root / "configuration.yaml").write_text(
            "homeassistant:\n"
            "  time_zone: America/Los_Angeles\n"
            "  packages: !include_dir_named packages\n"
            "recorder:\n"
            "  commit_interval: 1\n"
            "notify:\n"
        )
        self.sent = []
        self.tile_states = None
        self.hass = None
        self.internet = FakeInternet()
        for target, replacement in {
            "homeassistant.components.ping.helpers.async_ping": self.ping,
            "homeassistant.components.ping._can_use_icmp_lib_with_privilege": AsyncMock(
                return_value=False
            ),
        }.items():
            patcher = patch(target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addAsyncCleanup(self.stop_core)

        # The two Ping entries are made in the UI on the Green, so make them the
        # same way here, and switch on the loss sensors, which are off by default.
        await self.start_core()
        self.internet.instant = True
        for address, name in TARGETS.items():
            await self.hass.config_entries.flow.async_init(
                "ping", context={"source": "user"}, data={"host": address}
            )
            await self.settle()
            (entry,) = [
                e for e in self.hass.config_entries.async_entries("ping") if e.title == address
            ]
            registry = er.async_get(self.hass)
            for domain, unique_id, entity_id in (
                ("binary_sensor", entry.entry_id, f"binary_sensor.ping_{name}"),
                ("sensor", f"{entry.entry_id}-loss", f"sensor.ping_{name}_packet_loss"),
            ):
                registry.async_update_entity(
                    registry.async_get_entity_id(domain, "ping", unique_id),
                    new_entity_id=entity_id,
                    disabled_by=None,
                )
            await self.hass.config_entries.async_reload(entry.entry_id)
        self.internet.instant = False
        await self.minutes(12)
        self.assertEqual(self.tile, "off")
        self.assertEqual(self.sent, [])
        self.tile_states = ["off"]

    async def ping(self, *args, **kwargs):
        return await self.internet.ping(*args, **kwargs)

    async def start_core(self):
        self.hass = hass = HomeAssistant(str(self.root))
        hass.config.skip_pip = True
        loader.async_setup(hass)
        self.internet.instant = True
        config = await conf_util.async_hass_config_yaml(hass)
        self.assertIsNotNone(await bootstrap.async_from_config_dict(config, hass))
        self.telegram = FakeTelegram(self.sent)
        await hass.data[notify.DATA_COMPONENT].async_add_entities([self.telegram])
        self.router(0.0)
        await hass.async_start()
        await hass.async_block_till_done()
        self.internet.instant = False

    async def stop_core(self):
        if self.hass:
            self.internet.stopping.set()
            await self.hass.async_stop(force=True)
            # A real stop ends the process, and its timers with it.
            asyncio.get_running_loop().cancel_timers()
            self.hass = None
            self.internet.stopping.clear()

    async def restart(self, down_minutes=1, killed=False):
        """Stop and start again. A killed core only has what was already on disk."""
        if killed:
            # Home Assistant saves states every 15 minutes. Right before the kill is
            # the worst case: the saved values are the ones from the trouble.
            await restore_state.async_get(self.hass).async_dump_states()
            await get_instance(self.hass).async_block_till_done()
            on_disk = self.root.with_name(self.root.name + "-killed")
            shutil.copytree(self.root, on_disk)
            self.addCleanup(shutil.rmtree, on_disk, ignore_errors=True)
        await self.stop_core()
        if killed:
            self.root = on_disk
        Clock.skipped += down_minutes * 60
        await self.start_core()

    async def settle(self):
        """Run everything that is due now, including work in other threads."""
        loop = asyncio.get_running_loop()
        while True:
            await asyncio.sleep(0)
            threads = [f for f in self.hass._tasks if not isinstance(f, asyncio.Task)]
            if threads:
                await asyncio.wait(threads)
            elif not loop.busy():
                return

    async def minutes(self, count):
        """Let time pass, one timer at a time."""
        loop = asyncio.get_running_loop()
        end = loop.time() + count * 60
        while True:
            await self.settle()
            self.look()
            due = loop.next_timer()
            if due is None or due > end:
                Clock.skipped += max(0, end - loop.time())
                await self.settle()
                self.look()
                return
            Clock.skipped += max(0, due - loop.time())

    def look(self):
        """Note what the tile says. In every test, OK needs results from both targets."""
        if self.tile_states is None:
            return
        if self.tile_states[-1:] != [self.tile]:
            self.tile_states.append(self.tile)
        if self.tile == "off":
            for address, results in self.internet.results.items():
                recent = [at for at in results if time.time() - at < 10 * 60]
                # A check takes 60 to 90 seconds, so five minutes hold at least four.
                self.assertGreaterEqual(len(recent), 4, f"OK without results from {address}")

    def loss(self, google, cloudflare):
        self.internet.loss = {GOOGLE: google, CLOUDFLARE: cloudflare}

    def router(self, loss):
        self.hass.states.async_set(ROUTER, "unavailable" if loss is None else loss)

    async def during(self, count, google, cloudflare):
        self.loss(google, cloudflare)
        await self.minutes(count)

    async def tiles(self, count, google, cloudflare):
        """The same, and return what the tile said, in order."""
        self.tile_states = []
        await self.during(count, google, cloudflare)
        return self.tile_states

    async def alert(self):
        """Both targets lose 8% until the phone hears about it."""
        await self.during(10, 8, 8)
        self.assertSent(LOSING)

    @property
    def tile(self):
        return self.hass.states.get(TILE).state

    def assertSent(self, *titles):
        self.assertEqual([title for _, title, _ in self.sent], list(titles))

    def assertLastSays(self, *parts):
        message = self.sent[-1][2]
        for part in parts:
            self.assertIn(part, message)

    # What the alert measures

    async def test_only_one_target_recovers(self):
        await self.alert()
        await self.during(30, 0, 8)
        self.assertSent(LOSING, PARTLY)
        self.assertLastSays(
            "Google, 10 min: 0.0%",
            "Cloudflare, 10 min: 8.0%",
            "Google is back under 3%, Cloudflare is not.",
        )

    async def test_the_two_targets_swap(self):
        await self.alert()
        await self.during(13, 0, 8)
        await self.during(45, 8, 0)
        self.assertSent(LOSING, PARTLY)
        self.assertLastSays("Cloudflare is back under 3%, Google is not.")

    async def test_both_targets_recover(self):
        await self.alert()
        await self.during(30, 0, 0)
        self.assertSent(LOSING, RECOVERED)
        self.assertLastSays(
            "Google, 10 min: 0.0%", "Cloudflare, 10 min: 0.0%", "Both are back under 3%."
        )

    async def test_total_loss(self):
        await self.during(15, 100, 100)
        await self.during(35, 0, 0)
        self.assertSent(LOSING, RECOVERED)

    async def test_the_line_is_3_percent_on_both_targets(self):
        await self.during(25, 2, 100)
        self.assertSent()
        await self.during(15, 3, 100)
        self.assertSent(LOSING)

    async def test_the_router_reading_changes_the_conclusion(self):
        for loss, reading, conclusion in (
            (0.0, "Router, 1 min: 0.0%", "probably the router or past it"),
            (25.0, "Router, 1 min: 25.0%", "may be inside the home"),
            (None, "Router, 1 min: no reading", "inside the home or past the router"),
        ):
            with self.subTest(loss):
                self.sent.clear()
                self.router(loss)
                await self.alert()
                self.assertLastSays(
                    reading, conclusion, "Router to internet: no sensor for this"
                )
                await self.during(30, 0, 0)

    # OK is a finding, not a default

    async def test_loss_that_goes_on_after_a_gap_never_reads_as_ok(self):
        for minutes, gap in ((7, "fails"), (8, "hangs"), (40, "fails"), (40, "hangs")):
            with self.subTest(minutes=minutes, gap=gap):
                self.sent.clear()
                await self.alert()
                await self.during(minutes, gap, gap)
                shown = await self.tiles(10, 8, 8)
                self.assertNotIn("off", shown)
                self.assertEqual(shown[-2:], ["unknown", "on"])
                self.assertSent(LOSING)
                await self.during(40, 0, 0)

    async def test_ok_comes_back_after_five_minutes_of_results(self):
        # Two targets are measured, and it takes both to be bad. So OK after a gap
        # also covers one target that still loses pings, and the message says so.
        for cloudflare, closing in ((0, RECOVERED), (8, PARTLY)):
            with self.subTest(cloudflare=cloudflare):
                self.sent.clear()
                await self.alert()
                await self.during(40, "fails", "fails")
                self.assertEqual(await self.tiles(4, 0, cloudflare), ["unavailable", "unknown"])
                self.assertEqual(await self.tiles(4, 0, cloudflare), ["unknown", "off"])
                self.assertEqual(await self.tiles(30, 0, cloudflare), ["off"])
                self.assertSent(LOSING, closing)
                # New trouble is a new alert.
                self.assertEqual(await self.tiles(10, 8, 8), ["off", "on"])
                self.assertSent(LOSING, closing, LOSING)
                await self.during(30, 0, 0)

    async def test_trouble_that_starts_in_a_gap_does_not_read_as_ok(self):
        # The last good readings are still in the averages, on the far side of the gap.
        # After a gap of 3 or 4 minutes there are enough of them to keep the tile off
        # for about two minutes more. Without a gap, such trouble takes four to show.
        for minutes in (6, 7, 40):
            with self.subTest(minutes=minutes):
                self.sent.clear()
                await self.during(minutes, "fails", "fails")
                shown = await self.tiles(15, 8, 8)
                self.assertNotIn("off", shown)
                self.assertEqual(shown[-1], "on")
                self.assertSent(LOSING)
                await self.during(40, 0, 0)

    async def test_a_gap_on_one_target_is_a_gap(self):
        await self.during(40, 0, "fails")
        self.assertEqual(await self.tiles(10, 0, 0), ["unavailable", "unknown", "off"])
        self.assertSent()

    async def test_a_short_gap_needs_no_new_wait(self):
        await self.during(3, "fails", "fails")
        self.assertEqual(await self.tiles(60, 0, 0), ["unavailable", "off"])

    async def test_a_restart_or_a_config_deploy_is_not_a_recovery(self):
        async def deploy():
            await self.hass.services.async_call("homeassistant", "reload_all", blocking=True)

        for name, interrupt in (
            ("restart", self.restart),
            ("power cut", lambda: self.restart(killed=True)),
            ("deploy", deploy),
        ):
            with self.subTest(name):
                self.sent.clear()
                await self.alert()
                await interrupt()
                shown = await self.tiles(10, 8, 8)
                self.assertNotIn("off", shown)
                self.assertEqual(shown[-2:], ["unknown", "on"])
                await self.during(40, 0, 0)
                self.assertSent(LOSING, RECOVERED)
                await interrupt()
                shown = await self.tiles(10, 0, 0)
                self.assertEqual(shown[-2:], ["unknown", "off"])
                self.assertSent(LOSING, RECOVERED)

    # No extra messages

    async def test_short_dips_send_nothing(self):
        await self.alert()
        for _ in range(3):
            await self.during(12, 0, 0)
            await self.during(10, 8, 8)
        self.assertSent(LOSING)
        await self.during(30, 0, 0)
        self.assertSent(LOSING, RECOVERED)

    async def test_more_than_a_day_of_loss(self):
        await self.alert()
        await self.during(25 * 60, 8, 8)
        self.assertSent(LOSING)
        await self.during(30, 0, 0)
        self.assertSent(LOSING, RECOVERED)
        self.assertLastSays(f"The alert went off {self.sent[0][0]:on %b %-d at %-I:%M %p}")

    async def test_a_failed_first_send_still_gets_a_closing_message(self):
        self.telegram.broken = True
        await self.alert()
        self.telegram.broken = False
        await self.during(30, 0, 0)
        self.assertSent(LOSING, RECOVERED)
        self.assertLastSays(f"The alert went off {self.sent[0][0]:at %-I:%M %p}")

    # Lost and old readings

    async def test_trouble_on_both_sides_of_a_gap_is_one_alert(self):
        for google, cloudflare in (("fails", "fails"), (8, "fails"), ("hangs", "hangs")):
            with self.subTest(google=google, cloudflare=cloudflare):
                self.sent.clear()
                await self.alert()
                await self.during(40, google, cloudflare)
                await self.during(30, 8, 8)
                self.assertSent(LOSING)
                await self.during(40, 0, 0)
                self.assertSent(LOSING, RECOVERED)

    async def test_recovery_after_a_gap_is_measured_not_assumed(self):
        for cloudflare, closing in ((0, RECOVERED), (8, PARTLY)):
            with self.subTest(cloudflare=cloudflare):
                self.sent.clear()
                await self.alert()
                await self.during(40, "fails", "fails")
                self.assertSent(LOSING)
                await self.during(40, 0, cloudflare)
                self.assertSent(LOSING, closing)

    async def test_a_new_outage_after_a_gap_and_a_recovery_alerts(self):
        await self.alert()
        await self.during(40, "fails", "fails")
        await self.during(30, 0, 0)
        await self.during(15, 100, 100)
        self.assertSent(LOSING, RECOVERED, LOSING)

    async def test_results_that_never_come_back(self):
        for google, reading in (("fails", "no reading"), (0, "0.0%")):
            with self.subTest(google=google):
                self.sent.clear()
                await self.alert()
                await self.during(5 * 60 + 50, google, "fails")
                self.assertSent(LOSING)
                await self.during(4 * 60, google, "fails")
                self.assertSent(LOSING, UNKNOWN)
                self.assertLastSays(
                    f"Google, 10 min: {reading}", "Cloudflare, 10 min: no reading"
                )
                # The next real trouble is a new alert with its own closing.
                await self.during(20, 8, 8)
                self.assertSent(LOSING, UNKNOWN, LOSING)
                await self.during(40, 0, 0)

    async def test_a_hung_check_does_not_repeat_its_last_good_reading(self):
        await self.alert()
        await self.during(2, 0, 0)
        await self.during(40, "hangs", "hangs")
        self.assertEqual(self.tile, "unavailable")
        self.assertSent(LOSING)

    async def test_trouble_that_starts_while_results_are_missing(self):
        for gap, within in ((3, 5), (20, 15)):
            with self.subTest(gap=gap):
                self.sent.clear()
                await self.during(gap, "fails", "fails")
                self.assertEqual(self.tile, "unavailable")
                await self.during(within, 100, 100)
                self.assertSent(LOSING)
                await self.during(40, 0, 0)

    # An alert that has been open for more than 6 hours

    async def test_trouble_that_returns_may_alert_again(self):
        await self.alert()
        await self.during(6 * 60, 8, 8)
        await self.during(12, 0, 0)
        await self.during(15, 8, 8)
        self.assertSent(LOSING, LOSING)

    async def test_a_short_gap_is_not_new_trouble(self):
        await self.alert()
        await self.during(6 * 60, 8, 8)
        await self.during(3, "fails", "fails")
        await self.during(15, 8, 8)
        self.assertSent(LOSING)

    # Restarts, clean and killed

    async def test_restart_during_a_gap(self):
        for killed in (False, True):
            with self.subTest(killed=killed):
                self.sent.clear()
                await self.alert()
                await self.during(20, "fails", "fails")
                await self.restart(killed=killed)
                await self.during(20, "fails", "fails")
                await self.during(30, 8, 8)
                self.assertSent(LOSING)
                await self.during(40, 0, 0)
                self.assertSent(LOSING, RECOVERED)

    async def test_restart_during_the_15_minute_wait(self):
        for killed in (False, True):
            with self.subTest(killed=killed):
                self.sent.clear()
                await self.alert()
                await self.during(12, 0, 8)
                await self.restart(killed=killed)
                await self.during(30, 0, 8)
                self.assertSent(LOSING, PARTLY)
                await self.during(30, 0, 0)
                await self.during(10, 8, 8)
                self.assertSent(LOSING, PARTLY, LOSING)
                await self.during(30, 0, 0)

    async def test_restart_after_a_long_total_loss(self):
        # Home Assistant restores the last 100%, so the averages start high.
        for killed in (False, True):
            with self.subTest(killed=killed):
                self.sent.clear()
                await self.during(7 * 60, 100, 100)
                self.loss(0, 0)
                await self.restart(down_minutes=30, killed=killed)
                await self.during(45, 0, 0)
                self.assertSent(LOSING, RECOVERED)

    async def test_trouble_after_hours_without_home_assistant(self):
        for killed in (False, True):
            with self.subTest(killed=killed):
                self.sent.clear()
                await self.alert()
                await self.restart(down_minutes=8 * 60, killed=killed)
                await self.during(25, 8, 8)
                self.assertSent(LOSING, LOSING)
                await self.during(40, 0, 0)
                self.assertSent(LOSING, LOSING, RECOVERED)

    async def test_restart_during_a_total_loss(self):
        # Up to 2026.10, the Ping integration makes no loss sensor when its first
        # check gets no reply. Partial loss is then invisible until the next start,
        # and the tile must say so. Since 2026.11 it makes one that reads 100%.
        makes_sensor = (MAJOR_VERSION, MINOR_VERSION) >= (2026, 11)
        for after in (8, 0):
            with self.subTest(after=after):
                self.sent.clear()
                await self.during(12, 100, 100)
                await self.restart()
                await self.during(10, 100, 100)
                # Check the version rule against what Ping really did, so that this
                # test fails when Ping changes again, and does not pass by luck.
                for name in TARGETS.values():
                    sensor = self.hass.states.get(f"sensor.ping_{name}_packet_loss").state
                    self.assertEqual(sensor, "100.0" if makes_sensor else "unavailable")
                shown = await self.tiles(60, after, after)
                if not makes_sensor:
                    self.assertEqual(shown, ["on", "unknown", "unavailable"])
                    self.assertSent(LOSING)
                    await self.restart()
                    shown = await self.tiles(40, after, after)
                    self.assertEqual(shown[-2:], ["unknown", "on" if after else "off"])
                else:
                    self.assertEqual(shown, ["on"] if after else ["on", "off"])
                self.assertSent(*[LOSING] if after else [LOSING, RECOVERED])
                await self.during(40, 0, 0)
                self.assertSent(LOSING, RECOVERED)


if __name__ == "__main__":
    unittest.main()
