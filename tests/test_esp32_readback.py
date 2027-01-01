"""A written ESP32 command counts only once the port's state shows it.

The serial write returning 0 says that the bytes were sent, not that the
firmware acted. The firmware does not acknowledge a command, but prints every
port's state about once a second, so the state is read back.

In place of `cat <device>`, a real subprocess prints lines in the firmware's
format, through the real pipe and parser.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.exaviz import poe_readers
from custom_components.exaviz import switch as switch_module
from custom_components.exaviz.button import ExavizPoEPortResetButton
from custom_components.exaviz.poe_readers import esp32_port_confirms
from custom_components.exaviz.switch import ExavizPoEPortSwitch
from tests.module_asyncio import patch_module_asyncio

ON = "1-0: power-on 3 15.0 48.126 0.050/0.374 50.0 at "
SEARCHING = "1-0: detecting ? 0.0 0.000 0.000/0.374 50.0 at "
OFF = "1-0: disabled ? 0.0 0.000 0.000/0.374 50.0 at "
OTHER_ON = "0-0: power-on 3 15.0 48.126 0.050/0.374 50.0 at "
OTHER_OFF = "0-0: disabled ? 0.0 0.000 0.000/0.374 50.0 at "


class FakeEsp32:
    """Prints `script` (seconds to wait, line) in place of `cat <device>`."""

    def __init__(self, *script: tuple[float, str], then_end: bool = False) -> None:
        self.code = "import time\n" + "".join(
            f"time.sleep({wait}); print({line!r}, flush=True)\n" for wait, line in script
        ) + ("" if then_end else "time.sleep(60)\n")
        self.procs: list[asyncio.subprocess.Process] = []
        self.argv: list[tuple[str, ...]] = []

    async def exec(self, *argv: str, **kwargs) -> asyncio.subprocess.Process:
        self.argv.append(argv)
        proc = await asyncio.create_subprocess_exec(sys.executable, "-c", self.code, **kwargs)
        self.procs.append(proc)
        return proc


@contextlib.contextmanager
def _esp32(tmp_path, fake, *, window: float = 1.5, stale: float = 0.0, limit: float = 15):
    device = tmp_path / "pse"
    device.write_text("")
    with patch.object(poe_readers, "ESP32_DEVICE_PATHS", (tmp_path / "missing", device)), \
         patch.object(poe_readers, "ESP32_READBACK_SECONDS", window), \
         patch.object(poe_readers, "ESP32_READBACK_STALE_SECONDS", stale), \
         patch.object(poe_readers, "ESP32_READBACK_LIMIT", limit), \
         patch_module_asyncio(poe_readers, create_subprocess_exec=fake.exec):
        yield device


@pytest.mark.parametrize(
    ("lines", "enabled", "confirmed"),
    [
        ([OFF], False, True),
        ([ON], False, False),
        ([ON], True, True),
        ([SEARCHING], True, True),  # on, no device yet
        ([OFF], True, False),
        ([ON, OFF], False, True),  # the first line was printed before the command
        ([OFF, SEARCHING], True, True),
        ([OTHER_OFF, ON], False, False),  # another port's state does not count
        ([OTHER_ON, OFF], True, False),
    ],
)
@pytest.mark.asyncio
async def test_the_printed_state_decides(tmp_path, caplog, lines, enabled, confirmed):
    fake = FakeEsp32(*[(0, line) for line in lines])
    with _esp32(tmp_path, fake) as device, caplog.at_level(logging.WARNING):
        assert await esp32_port_confirms(1, 0, enabled) is confirmed
    assert fake.argv == [("cat", str(device))]
    assert fake.procs[0].returncode is not None  # nothing keeps reading the device
    assert "Could not read back" not in caplog.text


@pytest.mark.asyncio
async def test_a_silent_controller_did_not_act(tmp_path):
    """It prints every second, so no text at all means it is not running."""
    with _esp32(tmp_path, FakeEsp32(), window=0.5):
        assert await esp32_port_confirms(1, 0, False) is False


@pytest.mark.asyncio
async def test_only_old_text_and_then_silence_is_a_failure(tmp_path):
    """Text from before the command does not show that it is still running."""
    with _esp32(tmp_path, FakeEsp32((0, ON)), window=2, stale=1):
        assert await esp32_port_confirms(1, 0, False) is False


@pytest.mark.parametrize(
    "fake",
    [
        FakeEsp32((0, OTHER_ON), (0, "0.0 48.1"), (0, "-0: power-o")),
        FakeEsp32(then_end=True),  # `cat` failed: that says nothing about the ESP32
    ],
    ids=["no-line-for-the-port", "cat-ended"],
)
@pytest.mark.asyncio
async def test_an_unknown_state_is_logged_and_not_an_error(tmp_path, caplog, fake):
    """Another program may read the device too, and take part of the text."""
    with _esp32(tmp_path, fake), caplog.at_level(logging.WARNING):
        assert await esp32_port_confirms(1, 0, False) is True
    assert "Could not read back whether the PoE controller disabled port 1-0" in caplog.text


@pytest.mark.parametrize(
    ("lines", "confirmed"),
    [
        ([(0, ON), (2, OFF)], True),
        ([(0, OFF), (2, ON)], False),  # an early match proves nothing either
    ],
)
@pytest.mark.asyncio
async def test_lines_right_after_the_write_do_not_count(tmp_path, lines, confirmed):
    """They may be older than the command."""
    with _esp32(tmp_path, FakeEsp32(*lines), window=4, stale=1):
        assert await esp32_port_confirms(1, 0, False) is confirmed


@pytest.mark.asyncio
async def test_an_old_state_after_the_first_second_is_a_failure(tmp_path):
    """With the real timing: printed once a second, never the new state."""
    fake = FakeEsp32(*[(wait, ON) for wait in (0, 1, 1, 1, 1)])
    seconds, stale = poe_readers.ESP32_READBACK_SECONDS, poe_readers.ESP32_READBACK_STALE_SECONDS
    with _esp32(tmp_path, fake, window=seconds, stale=stale):
        assert await esp32_port_confirms(1, 0, False) is False


@pytest.mark.asyncio
async def test_no_cat_or_no_device_is_unknown(tmp_path):
    missing = MagicMock(exec=AsyncMock(side_effect=FileNotFoundError("cat")))
    with _esp32(tmp_path, missing):
        assert await esp32_port_confirms(1, 0, True) is True
    with patch.object(poe_readers, "ESP32_DEVICE_PATHS", (tmp_path / "missing",)):
        assert await esp32_port_confirms(1, 0, True) is True


@pytest.mark.asyncio
async def test_a_cancelled_read_back_stops_its_reader(tmp_path):
    fake = FakeEsp32((0, ON))
    with _esp32(tmp_path, fake, window=30):
        run = asyncio.ensure_future(esp32_port_confirms(1, 0, False))
        while not fake.procs:
            await asyncio.sleep(0.01)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
    assert fake.procs[0].returncode is not None


@pytest.mark.asyncio
async def test_a_reader_that_will_not_stop_does_not_keep_the_lock(tmp_path, caplog):
    """The poll needs the lock; the result already read still counts."""
    fake = FakeEsp32((0, OFF))
    start = fake.exec

    async def unkillable(*argv: str, **kwargs):
        proc = await start(*argv, **kwargs)
        stuck = MagicMock(stdout=proc.stdout, pid=proc.pid)
        stuck.wait = asyncio.Event().wait
        return stuck

    fake.exec = unkillable
    with _esp32(tmp_path, fake), patch.object(poe_readers, "ESP32_READER_KILL_WAIT", 0.1):
        try:
            assert await asyncio.wait_for(esp32_port_confirms(1, 0, False), 10) is True
        finally:
            for proc in fake.procs:
                proc.kill()
                await proc.wait()
        assert not poe_readers._esp32_read_lock().locked()
    assert "did not stop" in caplog.text


@pytest.mark.asyncio
async def test_a_poll_and_a_read_back_take_turns(tmp_path):
    """Two readers of the serial device would each get part of the text."""
    fake = FakeEsp32((0, OFF))
    polling, go_on = asyncio.Event(), asyncio.Event()

    async def poll():
        polling.set()
        await go_on.wait()
        return {}

    with _esp32(tmp_path, fake), \
         patch.object(poe_readers, "_read_all_esp32_data", side_effect=poll):
        running = asyncio.ensure_future(poe_readers.read_all_onboard_ports([]))
        await asyncio.wait_for(polling.wait(), 5)
        read_back = asyncio.ensure_future(esp32_port_confirms(1, 0, False))
        await asyncio.sleep(0.2)
        assert fake.procs == []
        go_on.set()
        assert await asyncio.wait_for(read_back, 10) is True
        await running


@pytest.mark.asyncio
async def test_a_poll_that_never_ends_does_not_hold_the_action(tmp_path, caplog):
    fake = FakeEsp32((0, OFF))
    with _esp32(tmp_path, fake, limit=0.3), caplog.at_level(logging.WARNING):
        async with poe_readers._esp32_read_lock():
            assert await asyncio.wait_for(esp32_port_confirms(1, 0, False), 5) is True
    assert fake.procs == []
    assert "Could not read back" in caplog.text


@pytest.mark.asyncio
async def test_a_long_wait_for_a_poll_does_not_cut_the_watch_short(tmp_path):
    """A line that comes later than the limit still counts."""
    fake = FakeEsp32((0.6, OFF))
    with _esp32(tmp_path, fake, window=10, limit=0.5):
        lock = poe_readers._esp32_read_lock()
        await lock.acquire()
        # (written=False, so an unknown state is not taken for a result.)
        read_back = asyncio.ensure_future(esp32_port_confirms(1, 0, False, False))
        await asyncio.sleep(0.4)
        lock.release()
        assert await asyncio.wait_for(read_back, 15) is True
        assert not lock.locked()


# --- the actions --------------------------------------------------------------


def _coordinator() -> MagicMock:
    coordinator = MagicMock(remote=None)
    coordinator.data = {"poe": {"onboard": {"ports": [{"port": 0, "poe_system": "onboard"}]}}}
    coordinator.async_request_refresh = AsyncMock()
    coordinator.config_entry.async_create_task.side_effect = (
        lambda _hass, coro, _name: asyncio.ensure_future(coro)
    )
    return coordinator


class Port:
    """poe0 behind an ESP32 that takes writes but may ignore a command."""

    def __init__(self, ignores: str = "", enabled: bool = True, times: int = 99) -> None:
        self.ignores, self.enabled, self.times = ignores, enabled, times
        self.calls: list[str] = []
        self.readable = True

    async def send(self, command: str) -> bool:
        await asyncio.sleep(0)  # a real write yields too
        self.calls.append(command)
        if command.split()[0] == self.ignores and self.times:
            self.times -= 1
        else:
            self.enabled = command.startswith("enable-port")
        return True  # the write itself went through

    async def link(self, _interface: str, action: str) -> bool:
        self.calls.append(f"link {action}")
        return True

    async def confirms(
        self, pse_num: int, port_num: int, enabled: bool, written: bool = True
    ) -> bool:
        assert (pse_num, port_num) == (1, 0)
        self.calls.append("read back")
        return self.enabled is enabled if self.readable else written

    @contextlib.contextmanager
    def patched(self):
        with patch.object(ExavizPoEPortSwitch, "_send_esp32_command", side_effect=self.send), \
             patch.object(ExavizPoEPortSwitch, "_run_ip_link", side_effect=self.link), \
             patch.object(switch_module, "esp32_port_confirms", self.confirms), \
             patch("custom_components.exaviz.button.esp32_port_confirms", self.confirms), \
             patch("custom_components.exaviz.button.RESET_RETRY_SECONDS", 0), \
             patch("custom_components.exaviz.button.RESET_POWER_OFF_SECONDS", 0):
            yield


@pytest.mark.asyncio
async def test_ignored_turn_off_fails_and_leaves_the_link():
    port = Port(ignores="disable-port")
    with port.patched(), pytest.raises(HomeAssistantError, match="did not disable port poe0"):
        await ExavizPoEPortSwitch(_coordinator(), "onboard", 0, "e").async_turn_off()
    assert port.calls == ["disable-port 1 0", "read back"]


@pytest.mark.asyncio
async def test_ignored_turn_on_fails():
    port = Port(ignores="enable-port", enabled=False)
    with port.patched(), pytest.raises(HomeAssistantError, match="did not enable port poe0"):
        await ExavizPoEPortSwitch(_coordinator(), "onboard", 0, "e").async_turn_on()
    assert port.calls == ["link up", "enable-port 1 0", "read back"]


OFF_STEP = ["disable-port 1 0", "read back"]
# Sent twice at once, in case one is lost.
ON_STEP = ["enable-port 1 0", "enable-port 1 0", "read back"]
RESET = [*OFF_STEP, "link down", "link up", *ON_STEP]


def _power_calls(port: Port) -> list[str]:
    """The calls without the link steps, which run next to them after a cancel."""
    return [call for call in port.calls if not call.startswith("link")]


def _button() -> ExavizPoEPortResetButton:
    button = ExavizPoEPortResetButton(_coordinator(), "onboard", 0, "e")
    button.hass = MagicMock()
    return button


@pytest.mark.parametrize(
    ("port", "message", "calls"),
    [
        (Port(), None, RESET),
        # No power cycle: the link is left alone.
        (Port("disable-port"), "did not disable port poe0", [*OFF_STEP, *ON_STEP[:2]]),
        (Port("enable-port", times=1), None, RESET),
        (Port("enable-port"), "did not turn port poe0 back on", RESET),
    ],
    ids=["acts", "ignores-off", "ignores-on-once", "ignores-on"],
)
@pytest.mark.asyncio
async def test_reset_reads_both_commands_back(port, message, calls):
    raises = (
        pytest.raises(HomeAssistantError, match=message)
        if message else contextlib.nullcontext()
    )
    with port.patched(), raises:
        await _button().async_press()
    assert port.calls == calls


@pytest.mark.asyncio
async def test_reset_cancelled_while_reading_back_turns_the_port_on():
    """Shutdown can cancel the cycle itself while it waits for "disabled"."""
    port, reading = Port(), asyncio.Event()
    confirms = port.confirms

    async def blocks_once(*args) -> bool:
        if not reading.is_set():
            reading.set()
            await asyncio.Event().wait()
        return await confirms(*args)

    port.confirms = blocks_once
    with port.patched():
        cycle = asyncio.ensure_future(_button()._power_cycle_onboard_port())
        await asyncio.wait_for(reading.wait(), 5)
        cycle.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cycle
    assert port.calls == ["disable-port 1 0", *ON_STEP[:2], *ON_STEP]
    assert port.enabled


@pytest.mark.parametrize(
    ("lost", "message"), [(1, "did not stop"), (99, "did not turn port poe0 back on")]
)
@pytest.mark.asyncio
async def test_reset_with_a_stuck_link_still_checks_the_power(lost, message):
    """The link step raises; a port that also stays off is the error shown."""
    port = Port("enable-port", times=lost)

    async def link(_interface: str, action: str) -> bool:
        port.calls.append(f"link {action}")
        raise HomeAssistantError("did not stop")

    port.link = link
    with port.patched(), pytest.raises(HomeAssistantError, match=message):
        await _button().async_press()
    assert port.calls == [*OFF_STEP, "link down", *ON_STEP]
    assert port.enabled is (lost == 1)


@pytest.mark.asyncio
async def test_reset_cancelled_with_a_lost_command_and_a_stuck_link():
    """Both enable-port commands go out before the link step that hangs."""
    port, waiting = Port("enable-port", times=1), asyncio.Event()

    async def link(_interface: str, action: str) -> bool:
        port.calls.append(f"link {action}")
        if action == "down":
            waiting.set()
            await asyncio.Event().wait()
        raise HomeAssistantError("did not stop")

    port.link = link
    with port.patched():
        cycle = asyncio.ensure_future(_button()._power_cycle_onboard_port())
        await asyncio.wait_for(waiting.wait(), 5)
        cycle.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cycle
    assert port.calls == [*OFF_STEP, "link down", *ON_STEP[:2], "link up", *ON_STEP]
    assert port.enabled


@pytest.mark.parametrize("stage", ["disable", "read off", "link down", "read on"])
@pytest.mark.parametrize("lost", [2, 99], ids=["both-lost", "all-lost"])
@pytest.mark.asyncio
async def test_reset_cancelled_with_both_turn_ons_lost_sends_them_again(
    stage, lost, caplog
):
    """At every step: a port still off is turned on again, or that is logged."""
    port, held = Port("enable-port", times=lost), asyncio.Event()

    def held_once(when, call):
        async def held_call(*args):
            result = await call(*args)
            if when(*args) and not held.is_set():
                held.set()
                await asyncio.Event().wait()
            return result
        return held_call

    port.send = held_once(
        lambda command: stage == "disable" and command.startswith("disable"), port.send
    )
    port.link = held_once(lambda _port, action: f"link {action}" == stage, port.link)
    port.confirms = held_once(
        lambda *args: stage == ("read on" if args[2] else "read off"), port.confirms
    )
    with port.patched():
        cycle = asyncio.ensure_future(_button()._power_cycle_onboard_port())
        await asyncio.wait_for(held.wait(), 5)
        cycle.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(cycle, 5)
    assert port.calls.count(ON_STEP[0]) == 4
    assert _power_calls(port)[-3:] == ON_STEP
    assert port.enabled is (lost == 2)
    assert ("poe0 may still be off" in caplog.text) is (lost == 99)


@pytest.mark.parametrize("failed_writes", [0, 1, 2, 99])
@pytest.mark.asyncio
async def test_reset_cancelled_with_an_unknown_state_logs_it(
    failed_writes, caplog
):
    """A state that cannot be read does not count as on, also when the writes
    went through: that does not say that the controller acted."""
    port, down = Port(), asyncio.Event()
    port.readable = False
    send, failures = port.send, [failed_writes]

    async def enable_fails(command: str) -> bool:
        if command.startswith("enable-port") and failures[0]:
            failures[0] -= 1
            port.calls.append(command)
            return False
        return await send(command)

    async def link(_interface: str, action: str) -> bool:
        port.calls.append(f"link {action}")
        if action == "down":
            down.set()
            await asyncio.Event().wait()
        return True

    port.send, port.link = enable_fails, link
    with port.patched():
        cycle = asyncio.ensure_future(_button()._power_cycle_onboard_port())
        await asyncio.wait_for(down.wait(), 5)
        cycle.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(cycle, 5)
    assert _power_calls(port) == [*OFF_STEP, *ON_STEP[:2], *ON_STEP]
    assert port.calls.count("link up") == 1
    assert port.enabled is (failed_writes < 99)
    assert "poe0 may still be off" in caplog.text


@pytest.mark.asyncio
async def test_reset_cancelled_with_a_turn_on_that_will_not_stop_sends_nothing_more():
    """Not even when the port reads as off: the stuck write may still land."""
    port, writing = Port("enable-port"), asyncio.Event()
    send = port.send

    async def stuck(command: str) -> bool:
        await send(command)
        if command.startswith("enable-port"):
            if not writing.is_set():
                writing.set()
                await asyncio.Event().wait()
            raise HomeAssistantError("did not stop")
        return True

    port.send = stuck
    with port.patched():
        cycle = asyncio.ensure_future(_button()._power_cycle_onboard_port())
        await asyncio.wait_for(writing.wait(), 5)
        cycle.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(cycle, 5)
    assert port.calls == [*OFF_STEP, "link down", "link up", *ON_STEP[:2]]


@pytest.mark.parametrize("failures", [1, 99])
@pytest.mark.asyncio
async def test_reset_cancelled_with_a_failed_link_up_tries_it_once_more(failures):
    """A link left down shows as off, also after a restart."""
    port, down, left = Port(), asyncio.Event(), [failures]

    async def link(_interface: str, action: str) -> bool:
        port.calls.append(f"link {action}")
        if action == "down":
            down.set()
            await asyncio.Event().wait()
        left[0] -= 1
        return left[0] < 0

    port.link = link
    with port.patched():
        cycle = asyncio.ensure_future(_button()._power_cycle_onboard_port())
        await asyncio.wait_for(down.wait(), 5)
        cycle.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(cycle, 5)
    assert port.calls == [
        *OFF_STEP, "link down", *ON_STEP[:2], "link up", "link up", *ON_STEP,
    ]


@pytest.mark.asyncio
async def test_reset_cancelled_with_a_hanging_link_up_still_retries_the_power():
    """Both turn-ons were lost; the next ones do not wait for `ip link`."""
    port, down = Port("enable-port", times=2), asyncio.Event()

    async def link(_interface: str, action: str) -> bool:
        port.calls.append(f"link {action}")
        down.set()
        await asyncio.Event().wait()

    port.link = link
    with port.patched():
        cycle = asyncio.ensure_future(_button()._power_cycle_onboard_port())
        await asyncio.wait_for(down.wait(), 5)
        cycle.cancel()
        async with asyncio.timeout(5):
            while not port.enabled or port.calls[-1] != "read back":
                await asyncio.sleep(0)
        assert "link up" in port.calls
        assert not cycle.done()  # still in `ip link`
        cycle.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(cycle, 5)
    assert _power_calls(port) == [*OFF_STEP, *ON_STEP[:2], *ON_STEP]


@pytest.mark.asyncio
async def test_reset_cancelled_with_a_hanging_read_back_still_brings_the_link_up():
    """And the turn-on went out twice before it. A second cancel, which ends
    that read-back, starts over."""
    port, down, up, reading = Port("enable-port", times=2), *(asyncio.Event() for _ in range(3))
    confirms = port.confirms

    async def link(_interface: str, action: str) -> bool:
        port.calls.append(f"link {action}")
        if action == "down":
            down.set()
            await asyncio.Event().wait()
        up.set()
        return True

    async def hangs_once(pse_num, port_num, enabled, written=True) -> bool:
        if enabled and not reading.is_set():
            reading.set()
            await asyncio.Event().wait()
        return await confirms(pse_num, port_num, enabled, written)

    port.link, port.confirms = link, hangs_once
    with port.patched():
        cycle = asyncio.ensure_future(_button()._power_cycle_onboard_port())
        await asyncio.wait_for(down.wait(), 5)
        cycle.cancel()
        await asyncio.wait_for(up.wait(), 5)
        await asyncio.wait_for(reading.wait(), 5)
        assert port.enabled and not cycle.done()
        cycle.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(cycle, 5)
    assert _power_calls(port) == [*OFF_STEP, *ON_STEP[:2] * 2, *ON_STEP]
    assert port.enabled


@pytest.mark.asyncio
async def test_reset_cancelled_again_in_its_turn_on_still_checks_the_power():
    """The stop cancels a stuck reset, and final shutdown may cancel it again."""
    port, writing = Port(), asyncio.Queue()
    send = port.send

    async def first_two_killed(command: str) -> bool:
        if command.startswith("enable-port") and port.calls.count(command) < 2:
            port.calls.append(command)
            writing.put_nowait(None)
            await asyncio.Event().wait()
        return await send(command)

    port.send = first_two_killed
    with port.patched():
        cycle = asyncio.ensure_future(_button()._power_cycle_onboard_port())
        for _ in range(2):
            await asyncio.wait_for(writing.get(), 5)
            cycle.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(cycle, 5)
    assert port.calls == [
        *OFF_STEP, "link down", "link up", *ON_STEP[:2], *ON_STEP,
    ]
    assert port.enabled


@pytest.mark.asyncio
async def test_reset_whose_writes_fail_with_an_unknown_state_says_it_may_be_off():
    """The disable may have landed, and no turn-on is known to have."""
    port = Port()
    port.readable = False
    port.send = AsyncMock(return_value=False)
    with port.patched(), pytest.raises(HomeAssistantError, match="did not turn port poe0 back on"):
        await _button().async_press()


@pytest.mark.asyncio
async def test_reset_cancelled_before_it_cut_the_power_sends_nothing():
    """The port may be off on purpose, so it is not turned on or read."""
    port, checking = Port(enabled=False), asyncio.Event()

    async def blocked(_interface: str) -> bool:
        checking.set()
        await asyncio.Event().wait()

    button = _button()
    button._check_power = True  # left by an earlier cycle
    with port.patched(), patch("custom_components.exaviz.button._ip_link_blocked", blocked):
        cycle = asyncio.ensure_future(button._power_cycle_onboard_port())
        await asyncio.wait_for(checking.wait(), 5)
        cycle.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cycle
    assert port.calls == []


@pytest.mark.parametrize("action", ["turn_on", "turn_off"])
@pytest.mark.parametrize("landed", [True, False])
@pytest.mark.asyncio
async def test_switch_write_that_timed_out_is_read_back(action, landed):
    """The write reports a failure, but the port's state decides."""
    turn_on = action == "turn_on"
    port = Port(enabled=turn_on is landed)

    async def times_out(command: str) -> bool:
        port.calls.append(command)
        return False

    port.send = times_out
    switch = ExavizPoEPortSwitch(_coordinator(), "onboard", 0, "e")
    raises = (
        contextlib.nullcontext() if landed
        else pytest.raises(HomeAssistantError, match="did not (en|dis)able port poe0")
    )
    with port.patched(), raises:
        await getattr(switch, f"async_{action}")()
    assert "read back" in port.calls
    assert ("link down" in port.calls) is (landed and not turn_on)


@pytest.mark.asyncio
async def test_reset_whose_turn_on_writes_time_out_but_land_succeeds():
    port = Port()
    send = port.send

    async def lands_late(command: str) -> bool:
        await send(command)
        return command.startswith("disable-port")

    port.send = lands_late
    with port.patched():
        await _button().async_press()
    assert port.calls == RESET


@pytest.mark.asyncio
async def test_a_failed_write_with_an_unknown_state_is_a_failure(tmp_path):
    with _esp32(tmp_path, FakeEsp32(then_end=True)):
        assert await esp32_port_confirms(1, 0, True, False) is False


@pytest.mark.parametrize("readable", [True, False])
@pytest.mark.parametrize("failing", [2, 3], ids=["first", "second"])
@pytest.mark.asyncio
async def test_reset_with_one_failed_turn_on_write_succeeds(failing, readable):
    port, writes = Port(), []
    port.readable = readable
    send = port.send

    async def one_enable_fails(command: str) -> bool:
        writes.append(command)
        if len(writes) == failing:
            return False
        return await send(command)

    port.send = one_enable_fails
    with port.patched():
        await _button().async_press()
    assert writes == ["disable-port 1 0", "enable-port 1 0", "enable-port 1 0"]
    assert port.enabled


@pytest.mark.parametrize(
    ("landed", "message"),
    [(False, "did not disable port poe0"), (True, "did not turn port poe0 back on")],
)
@pytest.mark.asyncio
async def test_reset_whose_writes_all_time_out_names_the_ports_real_state(landed, message):
    """A write that timed out may still have reached the controller."""
    port = Port(enabled=not landed)

    async def times_out(command: str) -> bool:
        port.calls.append(command)
        return False

    port.send = times_out
    with port.patched(), pytest.raises(HomeAssistantError, match=message):
        await _button().async_press()
    assert port.calls == ["disable-port 1 0", *ON_STEP]


@pytest.mark.asyncio
async def test_reset_cancelled_while_checking_the_power_leaves_it_on():
    port, reading = Port("enable-port", times=1), asyncio.Event()
    confirms = port.confirms

    async def blocks_on_enable(pse_num, port_num, enabled, written=True) -> bool:
        if enabled and not reading.is_set():
            reading.set()
            await asyncio.Event().wait()
        return await confirms(pse_num, port_num, enabled, written)

    port.confirms = blocks_on_enable
    with port.patched():
        cycle = asyncio.ensure_future(_button()._power_cycle_onboard_port())
        await asyncio.wait_for(reading.wait(), 5)
        cycle.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cycle
    # The read-back that was cancelled is done again, after another turn-on.
    assert port.calls == [*RESET[:-1], *ON_STEP]
    assert port.enabled
