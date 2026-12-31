"""A written ESP32 command counts only once the port's state shows it.

The serial write returning 0 says that the bytes were sent, not that the
firmware acted. The firmware does not acknowledge a command, but prints every
port's state about once a second, so the state is read back.

The ESP32 here is a script that `cat`s nothing: a real subprocess prints
lines in the firmware's format, through the real pipe and parser.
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


@pytest.mark.asyncio
async def test_only_an_early_old_state_is_not_held_against_the_command(tmp_path, caplog):
    """A line right after the write may be older than the command."""
    with _esp32(tmp_path, FakeEsp32((0, ON)), window=1, stale=1), \
         caplog.at_level(logging.WARNING):
        assert await esp32_port_confirms(1, 0, False) is True
    assert "Could not read back" in caplog.text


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

    def __init__(self, ignores: str = "", enabled: bool = True) -> None:
        self.ignores, self.enabled = ignores, enabled
        self.calls: list[str] = []

    async def send(self, command: str) -> bool:
        self.calls.append(command)
        if command.split()[0] != self.ignores:
            self.enabled = command.startswith("enable-port")
        return True  # the write itself went through

    async def link(self, _interface: str, action: str) -> bool:
        self.calls.append(f"link {action}")
        return True

    async def confirms(self, pse_num: int, port_num: int, enabled: bool) -> bool:
        assert (pse_num, port_num) == (1, 0)
        self.calls.append("read back")
        return self.enabled is enabled

    @contextlib.contextmanager
    def patched(self):
        with patch.object(ExavizPoEPortSwitch, "_send_esp32_command", side_effect=self.send), \
             patch.object(ExavizPoEPortSwitch, "_run_ip_link", side_effect=self.link), \
             patch.object(switch_module, "esp32_port_confirms", self.confirms), \
             patch("custom_components.exaviz.button.esp32_port_confirms", self.confirms), \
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


RESET = ["disable-port 1 0", "link down", "read back", "link up", "enable-port 1 0", "read back"]


@pytest.mark.parametrize(
    ("ignores", "message"),
    [
        ("", None),
        ("disable-port", "did not disable port poe0"),
        ("enable-port", "did not turn port poe0 back on"),
    ],
)
@pytest.mark.asyncio
async def test_reset_reads_both_commands_back(ignores, message):
    """An ignored disable-port means no power cycle; the reset still ends
    with the link up and enable-port sent."""
    port = Port(ignores=ignores)
    button = ExavizPoEPortResetButton(_coordinator(), "onboard", 0, "e")
    button.hass = MagicMock()
    raises = (
        pytest.raises(HomeAssistantError, match=message)
        if message else contextlib.nullcontext()
    )
    with port.patched(), raises:
        await button.async_press()
    assert port.calls == RESET
