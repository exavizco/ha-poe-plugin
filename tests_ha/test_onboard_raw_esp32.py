"""ESP32 port lines through the real parser and port reader into HA entities.

The other local tests use ready-made port dicts, so they cannot catch a state
the ESP32 spells differently from what the coordinator and card expect (#100).
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from custom_components.exaviz import poe_readers

from .local_board import patch_local_board
from .test_golden_local import local_entry

# poe4 delivers at 0 mA, poe5 is on but looking for a device, poe6 is switched
# off in Linux while its controller still delivers. poe4-poe7 are PSE 0.
ESP32_LINES = (
    "0-0: power-on 3 15.0 48.126 0.000/0.374 50.0 at ",
    "0-1: detecting ? 0.0 0.000 0.000/0.374 50.0 at ",
    "0-2: power-on 3 15.0 48.126 0.050/0.374 50.0 at ",
)


@pytest.fixture
async def raw_board(hass):
    parsed = [poe_readers._parse_esp32_line(line) for line in ESP32_LINES]
    assert None not in parsed
    esp32 = {(p["pse_num"], p["port_num"]): p for p in parsed}

    async def link_state(path):
        return "lowerlayerdown", path.name != "poe6", 0

    stack, reader = patch_local_board()
    reader.side_effect = poe_readers.read_all_onboard_ports
    for name, value in {
        "_read_all_esp32_data": AsyncMock(return_value=esp32),
        "_read_link_state": AsyncMock(side_effect=link_state),
        "_read_traffic_stats": AsyncMock(return_value=(0, 0)),
        "_get_connected_device_from_arp": AsyncMock(return_value=None),
    }.items():
        stack.enter_context(patch.object(poe_readers, name, value))
    stack.enter_context(patch("pathlib.Path.exists", return_value=True))
    entry = local_entry()
    entry.add_to_hass(hass)
    with stack:
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_powered_onboard_port_at_zero_current_shows_plugged(hass, raw_board):
    current = hass.states.get("sensor.onboard_port4_current")
    assert current.state == "0.0"
    assert current.attributes["status"] == "power on"
    assert hass.states.get("switch.onboard_port4").attributes["status"] == "power on"
    assert hass.states.get("binary_sensor.onboard_port4_plug").state == "on"
    # Control: a port still looking for a device is not plugged.
    assert hass.states.get("sensor.onboard_port5_current").attributes["status"] == "detecting"
    assert hass.states.get("binary_sensor.onboard_port5_plug").state == "off"


async def test_switched_off_onboard_port_still_shows_disabled(hass, raw_board):
    """The controller may still deliver after the link is set down."""
    assert hass.states.get("sensor.onboard_port6_current").attributes["status"] == "disabled"
    # This sensor is the port's power in watts. The controller's 48.126 V x 0.050 A is
    # kept while the link is down; without its line the fallback reports 0.0.
    assert hass.states.get("sensor.onboard_port6_current").state == "2.41"
    assert hass.states.get("switch.onboard_port6").state == "off"
